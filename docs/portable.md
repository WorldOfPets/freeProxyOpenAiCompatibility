# Portable-релизы (Windows и Linux)

Portable-архив — готовый набор с бинарным `uv`, лаунчером и wheel-пакетом
FreeProxyAPI. Скачали, распаковали, запустили — без прав администратора, без
`sudo` и без отдельной установки Python, Node.js или Go. Всё изменяемое
состояние остаётся в домашнем каталоге пользователя.

## Запуск

1. Скачайте из Releases архив `freeproxyapi-<version>-windows-x64-core.zip`
   (Windows) или `freeproxyapi-<version>-linux-x64-core.tar.gz` (Linux) и файл
   `SHA256SUMS`.
2. Проверьте checksum:
   - Windows: `Get-FileHash -Algorithm SHA256 <файл>`;
   - Linux: `sha256sum -c SHA256SUMS`.
3. Распакуйте в каталог, доступный на запись, и запустите:
   - Windows: `freeproxy-up.cmd`;
   - Linux: `./freeproxy-up`.
4. Данные появятся в `%LOCALAPPDATA%\FreeProxyAPI` (Windows) или
   `~/.local/share/freeproxy` (Linux). `secrets/` пуст до первого логина:
   токены появляются только после `freeproxy-auth login <provider>`.
5. Проверьте шлюз через `/health` и отправьте тестовое сообщение (команда — в
   чек-листе ниже). Остановка и логи: `freeproxy-down`, `freeproxy-logs`.

`core` не содержит Chromium: Qwen доустановит его командой `./install-browser`
(Windows: `install-browser.cmd`) или использует системный Chrome. `browser`
содержит Chromium и подходит для машин без интернета.

## Почему uv-bootstrap + wheel

Рассматривались четыре варианта:

| Вариант | Плюсы | Минусы |
| --- | --- | --- |
| PyInstaller one-folder | один каталог, без Python | отдельная сборка под каждую ОС, проблемы с Playwright и динамическими импортами, большой размер |
| Nuitka | нативный код, быстрый старт | долгая сборка, сложная поддержка Playwright/wasmtime, требует компилятор |
| Briefcase | готовые установщики | тяжёлый toolchain, меньше контроля над layout и обновлениями |
| **uv-bootstrap + wheel** | одинаковый код на Windows/Linux, hash-locked зависимости | первый запуск скачивает Python/зависимости |

Выбран последний вариант. Лаунчер при первом запуске:

1. запускает закреплённый бинарный `uv`, включённый в архив (или `FP_UV`, если
   задан пользователем явно);
2. создаёт venv и каталог установки Python в `FP_HOME`;
3. устанавливает wheel и зафиксированные в `uv.lock` зависимости из
   `requirements.txt`, проверяя SHA-256 каждого пакета;
4. запускает нужный модуль (`python -m freeproxy...`).

`uv`, Python и его кэш хранятся внутри `FP_HOME`. Повторные запуски используют
готовый venv и не требуют сети, если зависимости уже установлены.

## Где лежат данные

| ОС | По умолчанию | Переопределение |
| --- | --- | --- |
| Windows | `%LOCALAPPDATA%\FreeProxyAPI` | `FP_HOME` |
| Linux | `$XDG_DATA_HOME/freeproxy` (`~/.local/share/freeproxy`) | `FP_HOME` |
| Любая | каталог запуска (режим разработки) | `FP_HOME` |

На Windows ничего не записывается в `Program Files` и не требуется UAC:
данные и окружение остаются в `%LOCALAPPDATA%\FreeProxyAPI`.

Внутри `FP_HOME`:

```text
.env                     конфигурация (создаётся freeproxy-up)
.env.example             шаблон
config/providers.json    каталог провайдеров
secrets/tokens.json      токены провайдеров (создаётся при логине)
secrets/browser/         профили браузера
state/gateway.pid        PID фонового шлюза
state/gateway.log        лог шлюза
venv/                    приватное Python-окружение
python/                  управляемая версия Python
uv-cache/                кэш uv и загруженных wheel-файлов
ms-playwright/           Chromium для Qwen (browser-архив или после установки)
```

`FP_STATE_DIR` переопределяет только каталог `state/`. `XDG_STATE_HOME`
продолжает работать на Linux, поэтому существующие установки не ломаются.

## Сборка

Локально (на текущей ОС):

```bash
uv run python packaging/build_portable.py --core      # только core
uv run python packaging/build_portable.py             # core + browser
uv run python packaging/build_portable.py --browser   # только browser
```

Архивы появляются в `dist/portable/`:

```text
freeproxyapi-<version>-windows-x64-core.zip
freeproxyapi-<version>-windows-x64-browser.zip
freeproxyapi-<version>-linux-x64-core.tar.gz
freeproxyapi-<version>-linux-x64-browser.tar.gz
```

## Проверка архива

```bash
uv run python packaging/smoke_portable.py dist/portable/*-core.tar.gz
```

Скрипт распаковывает архив во временный каталог, задаёт временный `FP_HOME` и
запускает `freeproxy-doctor --help` через штатный лаунчер. Это проверяет весь
first-run путь: запуск bundled `uv`, создание venv, проверку хэшей зависимостей,
установку wheel и импорт пакета.

Ошибки в путях (нет архива или каталога, файл вместо каталога) выводятся в stderr
как `error: ...` с кодом 1, а неверные аргументы — с кодом 2, без traceback.

### Чек-лист на чистой виртуальной машине

1. Создать чистую VM без Python/uv/Node.js и без прав администратора.
2. Скачать `*-core.zip` (Windows) или `*-core.tar.gz` (Linux) и `SHA256SUMS`.
3. Проверить checksum:
   - Windows: `Get-FileHash -Algorithm SHA256 <файл>`;
   - Linux: `sha256sum -c SHA256SUMS`.
4. Распаковать в каталог, доступный на запись.
5. Запустить `freeproxy-up.cmd` / `./freeproxy-up`.
6. Убедиться, что создан `%LOCALAPPDATA%\FreeProxyAPI` или
   `~/.local/share/freeproxy`, а `secrets/` пуст до первого логина:
   токены появляются в нём только после `freeproxy-auth login`.
7. Выполнить `freeproxy-auth login <provider>` и отправить тестовое сообщение:
   ```bash
   curl -H "Authorization: Bearer <ключ>" \
        -H "Content-Type: application/json" \
        -d '{"model":"auto","messages":[{"role":"user","content":"ping"}]}' \
        http://127.0.0.1:8080/v1/chat/completions
   ```
8. Проверить, что `freeproxy-down` останавливает шлюз, а `freeproxy-logs`
   показывает лог.
9. Для Linux дополнительно: `./install-systemd.sh` и
   `systemctl --user status freeproxy.service`.

На Windows PowerShell нужен для запуска и защиты данных. Каталог с данными
(`FP_HOME`, по умолчанию `%LOCALAPPDATA%\FreeProxyAPI`) должен находиться на
NTFS, поскольку exFAT/FAT32 не поддерживают нужные ACL. Сам ZIP можно распаковать
в любой доступный для записи каталог; при нестандартном `FP_HOME` выберите
NTFS-путь. Если PowerShell или изменение ACL заблокировано политикой системы,
лаунчер остановится, а не запустит приложение с незащищёнными секретами.

## Systemd --user (Linux)

`install-systemd.sh` пишет unit в `~/.config/systemd/user/freeproxy.service`,
подставляет абсолютный путь к лаунчеру и `FP_HOME`, затем выполняет
`systemctl --user enable --now`. Root не нужен. Логи:

```bash
journalctl --user -u freeproxy.service -f
```

## Безопасность

- В архивах нет `.env`, токенов или ключей; `secrets/` создаётся при первом
  логине.
- `config/providers.json` содержит пустые `api_key`.
- `freeproxy-up` создаёт `.env` и backup-файлы с правами `0600` на POSIX. На
  Windows portable launcher защищает ACL корня `FP_HOME` и рекурсивно
  нормализует ACL существующих дочерних файлов/каталогов при первом запуске;
  reparse points в data tree отклоняются. `doctor` не выдаёт бессмысленное
  предупреждение про `chmod`.
- Все команды завершения процессов сначала проверяют командную строку
  (`/proc/<pid>/cmdline` или `Win32_Process`), поэтому чужие процессы не
  затрагиваются.

## CI и релизы

`.github/workflows/release.yml` запускается на тег `v*` и собирает матрицу
`windows-latest` + `ubuntu-latest`:

1. lint, format и тесты;
2. core- и browser-архивы;
3. smoke-тест core-архива;
4. публикация архивов, `SHA256SUMS` и CycloneDX SBOM в GitHub Release.

`.github/workflows/ci.yml` прогоняет тесты и собирает/проверяет core-архивы
на обеих ОС; POSIX-специфичные тесты помечены `requires_posix` и пропускаются
на Windows.

Версионирование, CHANGELOG и правила пересборки portable snapshot после
релиза описаны в [release.md](release.md).
