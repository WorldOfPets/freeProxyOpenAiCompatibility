# Portable-релизы (Windows и Linux)

Portable-архив: `uv`, лаунчер и wheel FreeProxyAPI без администратора, `sudo`, Python/Node.js/Go; состояние в домашнем каталоге.

## Запуск

1. Скачайте Releases: `freeproxyapi-<version>-windows-x64-core.zip` (Windows) или `freeproxyapi-<version>-linux-x64-core.tar.gz` (Linux) и `SHA256SUMS`.
2. Проверьте checksum: `Get-FileHash -Algorithm SHA256 <файл>` (Windows) или `sha256sum -c SHA256SUMS` (Linux).
3. Распакуйте в записываемый каталог; запустите `freeproxy-up.cmd` (Windows) / `./freeproxy-up` (Linux).
4. Данные: `%LOCALAPPDATA%\FreeProxyAPI` (Windows) / `~/.local/share/freeproxy` (Linux); `secrets/` пуст до `freeproxy-auth login <provider>`. Проверьте `/health` и тест (чек-лист ниже); стоп/логи — `freeproxy-down`, `freeproxy-logs`.

`core` без Chromium: `./install-browser` (`install-browser.cmd`) ставит его в `$FP_HOME/ms-playwright` (или системный Chrome). `browser`: Chromium в `$ROOT/ms-playwright` для офлайн-машин; лаунчеры предпочитают его и не копируют в `FP_HOME`.

## Почему uv-bootstrap + wheel

PyInstaller one-folder, Nuitka и Briefcase отклонены: uv-bootstrap + wheel: один код Windows/Linux, hash-locked зависимости. Первый запуск
берёт `uv` из архива (или `FP_UV`), создаёт venv и Python в `FP_HOME`, ставит wheel и зависимости `requirements.txt` (SHA-256), запускает
`python -m freeproxy...`; `uv`/Python/кэш — в `FP_HOME`, повторные запуски — без сети.

## Где лежат данные

|ОС|По умолчанию|Переопределение|
|---|---|---|
|Windows|`%LOCALAPPDATA%\FreeProxyAPI`|`FP_HOME`|
|Linux|`$XDG_DATA_HOME/freeproxy` (`~/.local/share/freeproxy`)|`FP_HOME`|
|Любая|каталог запуска (режим разработки)|`FP_HOME`|

Windows: без `Program Files` и UAC. Внутри `FP_HOME`:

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

Лаунчер не экспортирует `FP_PROVIDERS_FILE`, `FP_AUTH_STORE_PATH`, `FP_AUTH_BROWSER_DIR`: пути из `$FP_HOME/.env` или дефолтов Python от
`FP_HOME`. `PLAYWRIGHT_BROWSERS_PATH`: непустая переменная процесса; иначе непустое значение из `$FP_HOME/.env` (`KEY=value` без
shell/раскрытия переменных); иначе встроенный `ms-playwright` или `$FP_HOME/ms-playwright`.

## Сборка

```bash
uv run python packaging/build_portable.py --core
uv run python packaging/build_portable.py             # core + browser
uv run python packaging/build_portable.py --browser
```

Архивы в `dist/portable/`: `freeproxyapi-<version>-{windows-x64,linux-x64}-{core,browser}.zip|.tar.gz` (Windows — zip, Linux — tar.gz).

## Проверка архива

```bash
uv run python packaging/smoke_portable.py dist/portable/*-core.tar.gz
```

Скрипт распаковывает архив во временный каталог, задаёт `FP_HOME`, запускает `freeproxy-doctor --help` через лаунчер (first-run: bundled `uv`, venv, хэши, wheel, импорт). Ошибки путей/path traversal/опасных членов/битых архивов: `error: ...` в stderr, код `1`; неверные аргументы: `2`, без traceback.

### Чек-лист на чистой виртуальной машине

1. VM без Python/uv/Node.js и прав администратора.
2. Скачать `*-core.zip`/`*-core.tar.gz` и `SHA256SUMS`, проверить checksum, распаковать в записываемый каталог, запустить `freeproxy-up.cmd` / `./freeproxy-up`.
3. Проверить `%LOCALAPPDATA%\FreeProxyAPI`/`~/.local/share/freeproxy`; `secrets/` пуст до `freeproxy-auth login <provider>`.
4. Тест:

   ```bash
   curl -H "Authorization: Bearer <ключ>" \
        -H "Content-Type: application/json" \
        -d '{"model":"auto","messages":[{"role":"user","content":"ping"}]}' \
        http://127.0.0.1:8080/v1/chat/completions
   ```

5. `freeproxy-down`, `freeproxy-logs`; Linux — `./install-systemd.sh`, `systemctl --user status freeproxy.service`.

Windows: нужен PowerShell; `FP_HOME` (`%LOCALAPPDATA%\FreeProxyAPI`) только NTFS (exFAT/FAT32 без ACL). Блокировка PowerShell/ACL политикой останавливает лаунчер, а не запускает приложение с незащищёнными секретами.

## Systemd --user (Linux)

`install-systemd.sh`: unit `~/.config/systemd/user/freeproxy.service` (пути к лаунчеру и `FP_HOME`), затем `systemctl --user enable --now`; root не нужен. Логи: `journalctl --user -u freeproxy.service -f`.

## Безопасность

- В архивах нет `.env`, токенов, ключей; `secrets/` при первом логине; `config/providers.json` с пустыми `api_key`.
- `freeproxy-up`: `.env`/бэкапы `0600` (POSIX), каталог состояния `0700`, `gateway.log` `0600`, без symlink (симлинк/не-каталог/не-обычный
  файл отклоняются). Windows mode bits не применяет; portable launcher защищает ACL `FP_HOME`, рекурсивно нормализует ACL дочерних файлов
  при первом запуске; reparse points отклоняются.
- Завершение процессов проверяет командную строку (`/proc/<pid>/cmdline`, `Win32_Process` или `ps` на macOS/без `/proc`); на macOS дополнительно
  сверяется реальный исполняемый файл из `ps -o comm=` (`python*`/`freeproxy`), поэтому `tail`/`git`/`cat` с `freeproxy` в аргументах не
  принимаются за шлюз. Чужие не затрагиваются.

## CI и релизы

`.github/workflows/release.yml` (тег `v*`, Windows + Linux): lint/format/тесты, core/browser-архивы, smoke core, публикация архивов,
`SHA256SUMS`, CycloneDX SBOM в GitHub Release. `ci.yml`: тесты на `ubuntu-latest`, `windows-latest` и hosted Intel-раннере `macos-15-intel`
(отдельный job `test-macos`), core-архивы собираются/проверяются только на Windows и Linux; POSIX-тесты помечены `requires_posix`
и пропускаются на Windows. macOS в CI проверяется только тестами — portable-сборка для macOS не выпускается.
Версионирование, CHANGELOG, пересборка snapshot: [CONTRIBUTING.md](../CONTRIBUTING.md#releases).
