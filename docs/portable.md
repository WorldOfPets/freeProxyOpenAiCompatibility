# Portable-релизы (Windows и Linux)

Portable-архив: `uv`, лаунчер, wheel FreeProxyAPI без администратора/`sudo`/Python/Node.js/Go; состояние в домашнем каталоге.

## Запуск

1. Скачайте `freeproxyapi-<version>-{windows-x64-core.zip,linux-x64-core.tar.gz}` и `SHA256SUMS`; проверьте SHA-256 (`Get-FileHash`/`sha256sum -c`).
2. Распакуйте в записываемый каталог; запустите `freeproxy-up.cmd`/`./freeproxy-up`. Данные: `%LOCALAPPDATA%\FreeProxyAPI`/`~/.local/share/freeproxy`; `secrets/` пуст до логина; `/health`: чек-лист ниже; стоп/логи: `freeproxy-down`, `freeproxy-logs`.

`core` без Chromium: `install-browser` ставит в `$FP_HOME/ms-playwright`/системный Chrome. `browser`: Chromium в `$ROOT/ms-playwright` офлайн; лаунчеры предпочитают его.

## Почему uv-bootstrap + wheel

PyInstaller/Nuitka/Briefcase отклонены: uv-bootstrap + wheel, один код Windows/Linux, hash-locked зависимости. Первый запуск берёт `uv` из архива (или `FP_UV`) и создаёт venv/Python/зависимости в `FP_HOME`; дальше без сети.

## Где лежат данные

|ОС|По умолчанию|Переопределение|
|---|---|---|
|Windows|`%LOCALAPPDATA%\FreeProxyAPI`|`FP_HOME`|
|Linux|`$XDG_DATA_HOME/freeproxy` (`~/.local/share/freeproxy`)|`FP_HOME`|
|Любая|каталог запуска (режим разработки)|`FP_HOME`|

Windows: без `Program Files` и UAC. В `FP_HOME`:

```text
.env                     конфигурация
.env.example             шаблон
config/providers.json    реестр провайдеров
secrets/tokens.json      токены (после логина)
secrets/browser/         профили браузера
state/gateway.pid        PID фонового шлюза
state/gateway.log        лог шлюза
venv/                    Python-окружение
python/                  управляемая версия Python
uv-cache/                кэш uv и wheel
ms-playwright/           Chromium для Qwen (core: ./install-browser)
```

`FP_STATE_DIR` меняет только `state/`; `XDG_STATE_HOME` на Linux работает.

Лаунчер читает пути из `$FP_HOME/.env`/дефолтов без экспорта `FP_PROVIDERS_FILE`, `FP_AUTH_STORE_PATH`, `FP_AUTH_BROWSER_DIR`. `PLAYWRIGHT_BROWSERS_PATH`: непустая из env, затем `$FP_HOME/.env`; иначе `ms-playwright`/`$FP_HOME/ms-playwright`.

## Сборка

```bash
uv run python packaging/build_portable.py --core
uv run python packaging/build_portable.py             # core + browser
uv run python packaging/build_portable.py --browser
```

Архивы в `dist/portable/`: `freeproxyapi-<version>-{windows-x64,linux-x64}-{core,browser}.zip|.tar.gz` (Windows zip, Linux tar.gz).

## Проверка архива

```bash
uv run python packaging/smoke_portable.py dist/portable/*-core.tar.gz
```

Скрипт распаковывает архив временно, задаёт `FP_HOME`, запускает `freeproxy-doctor --help` через лаунчер. Ошибки путей/архивов: `error: ...` в stderr, код `1`; аргументы `2`, без traceback.

### Чек-лист на чистой VM

1. VM без Python/uv/Node.js и прав администратора.
2. Скачать `*-core.zip`/`*-core.tar.gz` и `SHA256SUMS`, сверить checksum, распаковать в записываемый каталог, запустить `freeproxy-up.cmd` / `./freeproxy-up`.
3. Проверить `%LOCALAPPDATA%\FreeProxyAPI`/`~/.local/share/freeproxy`; `secrets/` пуст до `freeproxy-auth login <provider>`; `/health` и `/v1/chat/completions` (Bearer-ключ).
4. `freeproxy-down`, `freeproxy-logs`; Linux: `./install-systemd.sh`, `systemctl --user status freeproxy.service`.

Windows: нужен PowerShell; `FP_HOME` только NTFS (exFAT/FAT32 без ACL). Блокировка PowerShell/ACL останавливает запуск без защиты.

## Systemd --user (Linux)

`install-systemd.sh`: unit `~/.config/systemd/user/freeproxy.service`, `systemctl --user enable --now`. Логи: `journalctl --user -u freeproxy.service -f`.

## Безопасность

- В архивах нет `.env`, токенов, ключей; `secrets/` при первом логине; `config/providers.json` с пустыми `api_key`.
- `freeproxy-up`: `.env`/бэкапы `0600` (POSIX), state `0700`, `gateway.log` `0600`, symlink/не-каталог/не-обычный файл отклоняются. Windows mode bits игнорирует;
  portable-лаунчер при запуске нормализует ACL `FP_HOME` и доступных детей через handle: reparse/алиасы/subst отклоняются до корня тома,
  неоткрываемый ребёнок до DACL: fail closed (без маркера, root ACL цел); hard links: read-only маркеры отвязываются, файлы в `venv/`/`uv-cache/` заменяются копиями (приватный DACL при создании;
  атрибуты, Creation/LastWrite; LastAccess может обновиться; сбой подмены возвращает бэкап), внешние ссылки целы, прочие отклоняются (`UV_LINK_MODE=copy`, `--link-mode copy`); подмена при запуске не гарантируется,
  владелец проверяется/чинится, нужен абсолютный `%SystemRoot%` PowerShell; `.freeproxy-acl-v2`: fingerprint, не пропуск проверки.
- Завершение процессов сверяет командную строку (`/proc/<pid>/cmdline`, `Win32_Process`, `ps`); macOS: `ps -o comm=` (`python*`/`freeproxy`), чтобы `tail`/`git`/`cat` с `freeproxy` не считались шлюзом.

## CI и релизы

`.github/workflows/release.yml` (тег `v*`, Windows + Linux): lint/format/тесты, core/browser-архивы, smoke core, публикация, `SHA256SUMS`, CycloneDX SBOM. `ci.yml`: тесты `ubuntu-latest`, `windows-latest`, `macos-15-intel` (`test-macos`); POSIX-тесты: `requires_posix`
(skip Windows); macOS только тесты; `desktop-runtime`: build+smoke (Ubuntu/Windows); `desktop-nsis`: NSIS build+silent-install smoke (Windows); `ui-layout.yml` `desktop-window`: xvfb-проверка окна.
Версионирование, CHANGELOG, пересборка snapshot: [CONTRIBUTING.md](../CONTRIBUTING.md#releases).

## Desktop runtime (офлайн)

```bash
uv run python packaging/desktop/build_runtime.py
uv run python packaging/desktop/smoke_runtime.py --relocate
```

Пины PBS: `packaging/desktop/runtime_pins.json` (Windows/Linux x64, CPython 3.12.16, `install_only_stripped`); URL только `https://github.com/astral-sh/python-build-standalone/releases/download/...` (редиректы GitHub hosts). Архив:
`packaging/desktop/dist/<platform>/runtime.zip`; entrypoint: `python/python.exe` (Windows) / `python/bin/python3` (Linux); `runtime_manifest.json` без секретов; кэш gitignored; лимиты ≤10000 членов/1 GiB. Smoke распаковывает с allowlist env (без
секретов/прокси), задаёт `FP_HOME`, проверяет `freeproxy.contract.cli status --no-network` и импорт.

В desktop-приложении ([desktop.md](desktop.md)) `runtime.zip` распаковывается супервизором в `FP_HOME/runtime/<version>/`.
Python находит корень по `runtime_manifest.json` рядом с `sys.prefix` (`paths.runtime_root`/`runtime_asset`)
и читает оттуда `.env.example`, `config/providers.json`, `examples/opencode*.jsonc`; в checkout и portable порядок
прежний.
