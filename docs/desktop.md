# Desktop-приложение FreeProxyAPI

Оболочка Tauri v2 поверх шлюза и `/ui`: `desktop-ui`, локальный мастер первого запуска, управление шлюзом, входы,
браузер и OpenCode без терминала.

## Архитектура

- `src-tauri/`: Tauri 2.13.1, плагины `dialog`, `single-instance`, `opener`; `tauri.conf.json`, capability
  `capabilities/launcher.json`, команды `src/command_names.rs` (28 команд, см. [desktop-contract.md](desktop-contract.md)).
- `desktop-ui/`: статический лаунчер (`index.html`, `app.js`, `styles.css`, локальные IBM Plex), без сборки и CDN;
  мастер из 5 шагов и экран остановленного шлюза, при завершении открывает `/ui`.
- `/ui` в десктопе: `base.html` подключает `theme-init.js` до CSS и `runtime.js` до `app.js`; шаблоны не содержат
  `data-runtime`. При `window.isTauri === true` и `window.__TAURI__.core.invoke` скрипт ставит `html[data-runtime="desktop"]`
  и `window.freeProxy.invoke`; без них веб-страница не меняется. Десктопные блоки (`desktop-*.js`, CSS по атрибуту)
  видны только с атрибутом.

Окно одно (`main`), 1180x780, минимум 960x640, по центру, заголовок FreeProxyAPI. Навигация разрешена только на
локальный origin лаунчера (`tauri://localhost` на POSIX, `http://tauri.localhost` на Windows) и точный loopback-origin
шлюза с путём `/ui`/`/ui/*`; внешние http(s)-ссылки открывает opener из Rust, новые окна запрещены. Повторный запуск
фокусирует существующее окно. Закрытие окна завершает приложение, но не шлюз: он запущен отсоединённым.

## Встроенный runtime

`packaging/desktop/runtime_pins.json` фиксирует CPython 3.12.16 (`install_only_stripped`), `build_runtime.py` собирает
`runtime.zip` с интерпретатором, зависимостями, wheel, `runtime_manifest.json`, `.env.example`, `config/providers.json`,
`examples/opencode*.jsonc` и лицензиями. Раскладка: `<runtime>/python/python.exe` (Windows) или
`<runtime>/python/bin/python3` (Linux), `sys.prefix` указывает на `<runtime>/python`.

Python видит runtime через `paths.runtime_root()`: родитель `sys.prefix` с обычным (не symlink) `runtime_manifest.json`.
`paths.runtime_asset()` находит шаблоны/примеры: `freeproxy-ctl init` берёт `config/providers.json`/`.env.example`,
OpenCode - `examples/opencode.jsonc`; в checkout и portable порядок прежний.

Rust-супервизор: `FP_HOME` совпадает с `paths.app_home()` (`%LOCALAPPDATA%\FreeProxyAPI`,
`${XDG_DATA_HOME:-~/.local/share}/freeproxy`; явный `FP_HOME` учитывается). Версия из манифеста -
`<freeproxy_version>-py<python_version>`, распаковка в `FP_HOME/runtime/<version>/` через staging и атомарное переименование;
целая установка переиспользуется. Отклоняются traversal, `\`, `:`, NUL, symlink/особые файлы, шифрование, >50000 записей,
>2 GiB распаковки и >64 KiB манифеста; entrypoint совпадает с платформой и является обычным файлом (0755 на POSIX).
Ошибки runtime дают `gateway_missing`.

Команды: `<entrypoint> -I -m freeproxy.contract.cli <args>`, cwd и `FP_HOME` в каталоге данных. В stdout читается один
JSON-envelope; сбой запуска/разбора даёт `backend_unavailable`; ctl-envelope возвращается как есть; секреты не логируются.

## Пользовательские сценарии

- Мастер: приветствие, выбор сервиса (DeepSeek первым, «Рекомендуем»), вход в браузере вручную (капча не обходится,
  «Открыть браузер ещё раз»/«Проверить снова»), браузер (Chrome/Chromium найден или «Скачать Chromium» с реальным
  прогрессом/отменой; на Linux при нехватке библиотек - `deps-check`/установка через `pkexec`, пароль в системном окне),
  проверка шлюза и адрес API. Прогресс мастера - в `state/desktop.json` (`settings_set`).
- Блок шлюза в сайдбаре (только десктоп): статус, «Запустить»/«Остановить»/«Перезапустить», занятость и ошибки
  (`port_in_use`, `start_timeout`, `state_busy`, `gateway_missing`, `backend_unavailable`). Пауза остаётся в
  «Настройках -> Дополнительно».
- OpenCode: статус/версия, подтверждение скачивания с URL/файлом/SHA-256/каталогом, проверка суммы и установка в
  каталог пользователя, настройка `opencode.jsonc` и плагина без ключа, запуск в терминале (при отказе - команда для
  копирования), ручной путь через нативный диалог.
- Настройки: панели «Браузер», «Данные приложения» (`fp_home` из `app_info`, предупреждение о токенах), диагностика.
- Сервисы: вход запускает фоновую задачу `auth` (`job_state`) с ручной проверкой.

Данные приложения (`FP_HOME`) содержат `.env`, `secrets/`, `state/` и runtime; не пересылайте их другим.

## IPC и права

Контракт: [desktop-contract.md](desktop-contract.md). Envelope:
`{schema_version:1, ok, command, data|error, warnings}`; синтезированные коды: `gateway_missing`,
`backend_unavailable`, `browser_deps_cancelled`, `dialog_failed`, `gateway_unavailable`, `state_busy`.

Жизненный цикл (`gateway_status/start/stop/restart`) сериализуется в Rust. Фоновые задачи `auth`, `browser_download`,
`browser_deps`, `opencode_install` работают деревом процессов: `auth_login_start` с `restart` и `browser_deps_cancel`
убивают дерево, выход приложения убивает все задачи. `download_progress` читает `FP_HOME/state/download.json` без ctl;
`pick_executable` открывает файловый диалог из Rust (`.exe` фильтр только на Windows); `open_ui` добавляет динамическую
capability точного loopback-origin перед переходом на `/ui`; `show_launcher` возвращает в лаунчер.

Права: локальная capability `launcher` (`local: true`) даёт только `allow-*` 28 команд для окна `main`; JS-прав
shell/fs/dialog/opener нет. Перед `open_ui` добавляется remote-capability с тем же `allow-*` для точного
`http://127.0.0.1:<port>`/`localhost:<port>`; отзывается только перезапуском приложения.

## Безопасность

- Только loopback; ключи, токены и cookies не показываются, не логируются и не попадают в команды/диалоги.
- CSP лаунчера строгий, с `connect-src 'self' ipc: http://ipc.localhost`; CSP `/ui` в Python также разрешает
  `ipc: http://ipc.localhost`. `unsafe-inline`/`unsafe-eval` не используются.
- Нет плагинов shell/fs: файлы, терминал и ссылки открывает Rust; новые окна запрещены.
- Zip runtime валидируется; `pick_executable` выбирает только файл (canonical-путь).
- Капча и вход выполняются человеком; обход не автоматизирован.

## Сборка и проверки

```bash
uv run python packaging/desktop/build_runtime.py --force
mkdir -p src-tauri/runtime && cp packaging/desktop/dist/linux-x64/runtime.zip src-tauri/runtime/runtime.zip
(cd src-tauri && cargo test --locked && npx --yes @tauri-apps/cli@2.13.1 build)
uv run pytest -q tests/test_desktop_ui.py tests/test_runtime_layout.py
```

`src-tauri/runtime/runtime.zip` и `src-tauri/target/` gitignored; CI job `desktop-appimage` (`ubuntu-22.04`,
webkit2gtk-4.1 и libfuse2) собирает runtime, гоняет `cargo test --locked`, собирает AppImage, печатает размер и SHA-256.
Для WSL нужны Linux-зависимости и Node; GUI проверяется моком `window.isTauri`/`window.__TAURI__.core.invoke`.

## Известные ограничения

- Windows NSIS-установщик и подпись - этап 3c; сейчас только `appimage` и локальная сборка.
- AppImage требует FUSE2 (`libfuse2`); в CI без дисплея GUI не запускается (xvfb не установлен).
- Трея нет; закрытие окна завершает приложение (шлюз остаётся).
- Устаревшая remote-capability после смены порта действует до перезапуска окна приложения.
