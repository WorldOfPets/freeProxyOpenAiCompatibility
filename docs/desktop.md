# Desktop-приложение FreeProxyAPI

Tauri v2 поверх шлюза и `/ui`.

## Архитектура

- `src-tauri/`: Tauri 2.13.1, плагины `dialog`/`single-instance`/`opener`; `tauri.conf.json`,
  `capabilities/launcher.json`, `src/command_names.rs` (28 локальных, 25 удалённых; [desktop-contract.md](desktop-contract.md)).
- `desktop-ui/`: лаунчер (`index.html`, `app.js`, `styles.css`, IBM Plex) без сборки/CDN; 5 шагов, экран остановленного шлюза, `/ui`.
- `/ui`: `base.html` грузит `theme-init.js` до CSS, `runtime.js` до `app.js`; шаблоны без `data-runtime`. При
  `window.isTauri === true` и `window.__TAURI__.core.invoke` ставится `html[data-runtime="desktop"]` и
  `window.freeProxy.invoke`; веб не меняется, десктопные `desktop-*.js`/CSS скрыты.

Одно видимое окно: `main` при старте, `main-<n>` на переходах лаунчер ↔ `/ui` (скрытое, фокус, закрытие старого). 1180x780, минимум 960x640, центр.
Навигация: только локальный origin (`tauri://localhost` POSIX, `http://tauri.localhost` Windows) и loopback-origin `/ui`/`/ui/*`; внешние ссылки: opener, новые окна запрещены.

## Встроенный runtime

`runtime.zip` (`runtime_pins.json`: CPython 3.12.16 `install_only_stripped`): Python/зависимости/wheel, `runtime_manifest.json`, `.env.example`, `config/providers.json`, `examples/opencode*.jsonc`;
entrypoint `<runtime>/python/python.exe` (Windows) или `<runtime>/python/bin/python3` (Linux).

Python: `paths.runtime_root()` требует рядом с `sys.prefix` обычный `runtime_manifest.json` ≤64 KiB (`schema_version:1`, строки `platform`/`entrypoint`/версий); `paths.runtime_asset()` отклоняет ссылки/выход за resolved-root.
Workspace/checkout-шаблоны важнее runtime; демо: `opencode.demo.jsonc` из runtime, `.env`/`opencode.jsonc` в `paths.working_dir()` (FP_HOME).

Rust: лаунчер задаёт `FP_HOME` (Windows desktop: `%LOCALAPPDATA%\FreeProxyAPI\data` поверх Python-дефолта
`freeproxy.paths.app_home` `%LOCALAPPDATA%\FreeProxyAPI` для portable/CLI; Linux: `${XDG_DATA_HOME:-~/.local/share}/freeproxy`;
явный `FP_HOME`). Каталог: `<freeproxy_version>-py<python_version>-<build_id>` (`built_at`/хэш манифеста);
распаковка в `FP_HOME/runtime/<version>/` (staging, атомарное переименование), переиспользование при совпавших манифесте/версии; старые каталоги чистятся при остановленном шлюзе (status/stop). Отклоняются link-like `FP_HOME`/`runtime`/root
ниже cwd/app-home/home/temp, traversal, `\`, `:`, NUL, symlink/особые файлы, шифрование, >50000 записей, >2 GiB распаковки, >64 KiB
манифеста; entrypoint платформенный (0755 POSIX). `runtime`: 0700, `.staging-*` чистятся; ошибки:
`gateway_missing`.

Команды: `<entrypoint> -I -m freeproxy.contract.cli <args>`, cwd, `FP_HOME`, `FP_STATE_DIR=<FP_HOME>/state`; stdout: JSON-envelope (`backend_unavailable` при сбое запуска/разбора; ctl-envelope: как есть), секреты не логируются;
stdout/stderr ≤4 MiB (`backend_unavailable` при переполнении, у задач). Таймауты: start/restart/stop 240/180 с (`start_timeout` + `timeout_seconds`), status 30 с, settings 15 с, deps-check 60 с, release-info 30 с, остальные 60 с (`backend_timeout`);
процесс убивается, ожидание.

## Пользовательские сценарии

- Старт: `wizard_state` только читает. `gateway_status`/`gateway_start`/`gateway_restart` без `FP_HOME/.env` или `config/providers.json` запускают `freeproxy-ctl init` под init-mutex; ошибка: `init_failed` без старта.
  Мастер: приветствие, сервис (DeepSeek первым, «Рекомендуем»), вход (капча вручную,
  «Открыть браузер ещё раз»/«Проверить снова»), браузер: найденный Chrome/Chromium не запускает
  `deps-check`; в лаунчере «Найден»/«Дальше», в `/ui` «Найден»; иначе «Скачать Chromium» в
  кэш Playwright (`PLAYWRIGHT_BROWSERS_PATH` или `~/.cache/ms-playwright`/`%LOCALAPPDATA%\ms-playwright`)
  с прогрессом/отменой; Linux: `deps-check`, установка через `pkexec` (пароль в системном окне); при
  `supported:false`: ручная `playwright install-deps`: копировать в терминал, затем «Проверить снова»;
  fallback: `sessionStorage` 10 мин (launcher/`/ui`: разные origin), сброс
  при браузере, пустых пакетах, ошибке проверки; проверка шлюза, адрес API, `state/desktop.json`.
  Без входа и браузера на шаге 3 вход не стартует: «Настроить браузер» пишет `wizard_step: 4`, открывая шаг 4
  («Назад»: шаг 3). С настроенным входом он показывает «Вход выполнен.»/«Дальше»; без браузера: нейтральный
  текст и «Настроить браузер», с браузером: «Открыть браузер ещё раз». Шаг 4: ссылка «Пропустить
  настройку браузера», шаг 5: кнопка «Продолжить без браузера» (вход есть, браузера нет) с предупреждением о
  Qwen и входе в сервисы.
  `init` сохраняет админ-ключ без `FP_LOCAL_UI=1` при явном `FP_LOCAL_UI=false` или непустом `FP_ADMIN_API_KEY` (небезопасные `FP_HOST`/proxy).
- Блок шлюза: статус, запуск/стоп/перезапуск, ошибки (`port_in_use`, `start_timeout`,
  `state_busy`, `gateway_missing`, `backend_unavailable`); пауза: «Настройки -> Дополнительно».
- OpenCode: статус/версия, подтверждение (URL/файл/SHA-256/каталог), сумма/установка, `opencode.jsonc`/плагин без ключа, терминал/fallback-команда, ручной путь. IPC `opencode_launch` игнорирует `base_url`/`allow_insecure_http`.
- Настройки: «Браузер», «Данные приложения» (`fp_home`, предупреждение о токенах), диагностика; «Сервисы»: фоновая `auth` с ручной проверкой.

Данные (`FP_HOME`): `.env`, `secrets/`, `state/`, runtime; не пересылать. Windows desktop `data/` вложен в portable-дефолт
`%LOCALAPPDATA%\FreeProxyAPI` (оба ACL-скрипта сосуществуют); старые данные из `%LOCALAPPDATA%\FreeProxyAPI` не
переносятся (Windows-сборок не было: перенесите вручную или войдите заново). `tauri dev` без `restrict-acl.ps1` -
экран ошибки; нужна bundled/installed сборка или resource рядом.

## IPC и права

Контракт и коды ошибок: [desktop-contract.md](desktop-contract.md). Envelope
`{schema_version:1, ok, command, data|error, warnings}`.

`gateway_status` без lifecycle-lock/`state_busy`; start/stop/restart сериализуются. Origin подтверждает только `status.up == true` или успешный start/restart; сброс: stop, не-up/ошибка status, сбой разбора.
Фоновые задачи (`auth`/`browser_download`/`browser_deps`/`opencode_install`): дерево процессов;
restart/cancel/выход останавливают и ждут reap. POSIX SIGTERM в ctl -> `KeyboardInterrupt`: `browser download` сразу force-kill группы и `cancelled`; root `pkexec`/`apt-get` переживают остановку. `download_progress` читает `state/download.json` без ctl;
`pick_executable`: диалог Rust (`.exe` фильтр Windows); `open_ui` создаёт `main-<n>` с capability метки, `show_launcher`: новое локальное окно.

Права: capability `launcher` (`local: true`, `windows: ["main*"]`) даёт `allow-*` 28 команд
`main*`; JS-прав shell/fs/dialog/opener нет. Удалённое окно получает capability с 25 командами `/ui` (без
`settings_set`, `open_ui`, `auth_login_state`) для точного `http://127.0.0.1:<port>`/`localhost:<port>` и уникальной
метки; старое закрывается. Capability привязана к метке до перезапуска.

## Безопасность

- Только loopback; ключи/токены/cookies не выводятся/логируются и не попадают в команды/диалоги.
- CSP лаунчера/`/ui`: `connect-src 'self' ipc: http://ipc.localhost`; без `unsafe-inline`/`unsafe-eval`.
- Нет shell/fs-плагинов: файлы/терминал открывает Rust.
- `pick_executable`: только файл; капча/вход вручную.
- Windows: до распаковки runtime `FP_HOME` получает приватный ACL (`restrict-acl.ps1`, `-Path <FP_HOME>`;
  handle-based DACL, reparse/алиасы/subst отклоняются, владелец проверяется/чинится; запуск чинит доступных
  root/потомков; неоткрываемый файл/каталог прерывает запуск без маркера/смены root ACL; hard links: read-only
  маркеры отвязываются/пересоздаются, файлы в `venv/`/`uv-cache/` заменяются независимыми копиями (приватный
  защищённый DACL; атрибуты/Creation/LastWrite; LastAccess может обновиться; внешняя ссылка цела; сбой возвращает
  бэкап), остальные отклоняются; `_bootstrap.cmd` форсирует `UV_LINK_MODE=copy`/`--link-mode copy`; подмена при
  запуске вне гарантии; `.freeproxy-acl-v2`: fingerprint, не пропуск; скрипт ≤120 с (kill дерева); каталог
  переоткрывается со сверкой identity; handle `data` удерживается; старт: `preparing.html`, окно нельзя закрыть
  до конца подготовки; ошибка: `data-dir-error.html#<code>` с подсказкой, fail closed).

## Сборка и проверки

AppImage требует `libwebkit2gtk-4.1-0`, `libgtk-3-0`, FUSE2/`libfuse2` или `--appimage-extract-and-run`;
Windows NSIS (`tauri.windows.conf.json`: `nsis`, `currentUser`, hook `windows/installer-hooks.nsh`, WebView2
bootstrapper (качает Evergreen; сбой: сообщение/прерывание) ставится без администратора в
`%LOCALAPPDATA%\FreeProxyAPI` (`/S` тихо), не подписан: SmartScreen «Неизвестный издатель»; деинсталляция удаляет
программу; `%LOCALAPPDATA%\FreeProxyAPI\data` сохраняется, если не выбран чекбокс «Удалить данные приложения» или
`/S /DELETEAPPDATA` (helper `delete-app-data.ps1` проверяет приложение, останавливает процессы под `data/`
(включая gateway), удаляет с повторами; ошибка прерывает деинсталляцию (программа/реестр/ярлыки
остаются; данные могут удалиться частично); ошибка: тихо - в консоль, интерактивно: сообщение,
`/P` молча; обычный `uninstall.exe /S` (NSIS-обёртка) даёт код 0; код 2 при неэкранированном
`_?=<каталог установки>` последним аргументом (копия нужна, чтобы удалить каталог установки);
родительский каталог portable и обновление данные не трогают).

```bash
uv run python packaging/desktop/build_runtime.py --force
mkdir -p src-tauri/runtime && cp packaging/desktop/dist/<platform>/runtime.zip src-tauri/runtime/runtime.zip
(cd src-tauri && npm ci && cargo test --locked && npm run tauri build)
# Windows: src-tauri/target/release/bundle/nsis/*-setup.exe
uv run pytest -q tests/test_desktop_ui.py tests/test_runtime_layout.py
```

CLI: `@tauri-apps/cli` 2.13.1 в `src-tauri/package-lock.json`; runtime.zip, `target/`, `node_modules/` gitignored.
CI `desktop-nsis` (`windows-latest`) и `desktop-appimage` (`ubuntu-22.04`): Rust 1.100.1, runtime, `npm ci`,
`cargo test --locked`, `npm run tauri build`, SHA-256 `runtime.zip`; AppImage `--appimage-extract`; NSIS `/S`, staging
smoke, запуск exe, ACL owner/SID (`Get-Acl`), деинсталляция `/S` (данные целы), `/S /DELETEAPPDATA` (удалён
`data/`, фейковый процесс убит) и отказ `/DELETEAPPDATA` на junction в `data` (код 2, программа/данные целы).
`release.yml`: AppImage/NSIS с portable, `SHA256SUMS`, attestations; CycloneDX SBOM только у portable-архивов.

Реальное окно: job `desktop-window` (`ui-layout.yml`, `ubuntu-22.04`, `xvfb`, `pull_request` по paths) собирает
debug-бинарник, запускает `xvfb-run` с `WEBKIT_DISABLE_COMPOSITING_MODE=1`, проверяет pid/`_NET_WM_NAME`/`xdotool`/
`xprop` (1180x780, минимум 960x640), сохраняет скриншот артефактом `desktop-window-screenshot`.
Локально:

```bash
xvfb-run -a -s "-screen 0 1440x900x24" env WEBKIT_DISABLE_COMPOSITING_MODE=1 \
  bash scripts/check_desktop_window.sh src-tauri/target/debug/freeproxy-desktop desktop-window.png
```

## Скриншоты

Лаунчер (`scripts/desktop_ui_screenshots.py`, fake bridge, 1180x780, без шлюза/сети):

![welcome](images/desktop/welcome.png) ![service](images/desktop/service.png)
![login-wait](images/desktop/login-wait.png) ![browser-found](images/desktop/browser-found.png)
![browser-missing](images/desktop/browser-missing.png) ![gateway-stopped](images/desktop/gateway-stopped.png)
![success](images/desktop/success.png) ![error](images/desktop/error.png)

```bash
uv run playwright install chromium  # один раз
uv run python scripts/desktop_ui_screenshots.py
```

## Известные ограничения

- Windows NSIS и AppImage не подписаны; MSI/macOS нет.
- CI не проверяет чистую VM, чекбокс удаления, обновление поверх; вручную: вход/
  капча, сообщение, OpenCode, чекбокс, `/S /DELETEAPPDATA`, без WebView2: см. CONTRIBUTING.
- xvfb-окно проверяет pid/размер/скриншот; сценарии: `check_desktop_ui.py` (fake bridge).
- Трея нет; закрытие окна завершает приложение, шлюз живёт.
