# Desktop-приложение FreeProxyAPI

Оболочка Tauri v2 поверх шлюза и `/ui`: лаунчер, мастер первого запуска, управление шлюзом, входы, браузер и OpenCode.

## Архитектура

- `src-tauri/`: Tauri 2.13.1, плагины `dialog`, `single-instance`, `opener`; `tauri.conf.json`, capability
  `capabilities/launcher.json`, `src/command_names.rs` (28 локальных, 25 удалённых; [desktop-contract.md](desktop-contract.md)).
- `desktop-ui/`: статический лаунчер (`index.html`, `app.js`, `styles.css`, IBM Plex), без сборки/CDN; 5 шагов мастера и
  экран остановленного шлюза, затем `/ui`.
- `/ui`: `base.html` грузит `theme-init.js` до CSS и `runtime.js` до `app.js`; шаблоны без `data-runtime`. При
  `window.isTauri === true` и `window.__TAURI__.core.invoke` ставится `html[data-runtime="desktop"]` и
  `window.freeProxy.invoke`; веб без них не меняется, десктопные `desktop-*.js`/CSS скрыты.

Одно видимое окно: `main` при старте, затем `main-<n>` на каждом переходе лаунчер ↔ `/ui` (новое скрытое, показ,
фокус, закрытие/уничтожение старого; метки не переиспользуются). 1180x780, минимум 960x640, центр, заголовок FreeProxyAPI.
Навигация - только локальный origin (`tauri://localhost` POSIX, `http://tauri.localhost` Windows) и подтверждённый
loopback-origin шлюза с `/ui`/`/ui/*`; внешние http(s)-ссылки открывает opener из Rust, новые окна запрещены. закрытие окна не останавливает шлюз.

## Встроенный runtime

`runtime.zip` (`runtime_pins.json`: CPython 3.12.16 `install_only_stripped`) содержит Python, зависимости, wheel,
`runtime_manifest.json`, `.env.example`, `config/providers.json`, `examples/opencode*.jsonc`; раскладка:
`<runtime>/python/python.exe` (Windows) или `<runtime>/python/bin/python3` (Linux).

Python: `paths.runtime_root()` принимает родителя `sys.prefix` только с обычным (не link) `runtime_manifest.json` ≤64 KiB,
JSON-объектом `schema_version:1` со строками `platform`/`entrypoint`/версий; `paths.runtime_asset()` проверяет компоненты
на ссылки и выход за resolved-root. Workspace/checkout-шаблоны важнее runtime; демо читает `opencode.demo.jsonc` из
runtime, а пишет `.env`/`opencode.jsonc` в `paths.working_dir()` (FP_HOME).

Rust: `FP_HOME` = `paths.app_home()` (`%LOCALAPPDATA%\FreeProxyAPI`, `${XDG_DATA_HOME:-~/.local/share}/freeproxy`; явный
`FP_HOME`). Версия каталога - `<freeproxy_version>-py<python_version>-<build_id>` (`built_at`/хэш манифеста);
распаковка в `FP_HOME/runtime/<version>/` через staging и атомарное переименование; старые сборки той же базовой версии
удаляются, переиспользование лишь при совпавших манифесте и версии. Отклоняются link-like `FP_HOME`/`runtime`/root
ниже cwd/app-home/home/temp, traversal, `\`, `:`, NUL, symlink/особые файлы, шифрование, >50000 записей, >2 GiB распаковки, >64 KiB
манифеста; entrypoint совпадает с платформой (0755 POSIX). `runtime` - 0700, осиротевшие `.staging-*` чистятся; ошибки -
`gateway_missing`.

Команды: `<entrypoint> -I -m freeproxy.contract.cli <args>`, cwd и `FP_HOME` в данных; stdout - один JSON-envelope
(`backend_unavailable` при сбое запуска/разбора), ctl-envelope - как есть, секреты не логируются. stdout/stderr ≤4 MiB
(`backend_unavailable` при переполнении; у задач тоже). Таймауты: start/restart/stop 240/180 с (`start_timeout` +
`timeout_seconds`), status 30 с, settings 15 с, deps-check 60 с, release-info 30 с, остальные 60 с (`backend_timeout`);
процесс убивается, дожидается, чтение не висит.

## Пользовательские сценарии

- Первый запуск: `wizard_state` только читает. `gateway_status`/`gateway_start`/`gateway_restart` при отсутствии
  `FP_HOME/.env` или `config/providers.json` запускают `freeproxy-ctl init` под init-mutex; ошибка init возвращается
  (`init_failed`) без старта. Мастер: приветствие, сервис (DeepSeek первым, «Рекомендуем»), ручной вход в браузере
  (капча не обходится, «Открыть браузер ещё раз»/«Проверить снова»), браузер (Chrome/Chromium или «Скачать Chromium» с
  реальным прогрессом/отменой; Linux: `deps-check`/установка через `pkexec`, пароль в системном окне), проверка шлюза и
  адрес API; прогресс в `state/desktop.json`.
- Блок шлюза (десктоп): статус, «Запустить»/«Остановить»/«Перезапустить», ошибки (`port_in_use`, `start_timeout`,
  `state_busy`, `gateway_missing`, `backend_unavailable`); пауза - в «Настройки -> Дополнительно».
- OpenCode: статус/версия, подтверждение скачивания (URL/файл/SHA-256/каталог), проверка суммы и установка, настройка
  `opencode.jsonc`/плагина без ключа, запуск в терминале (fallback-команда), ручной путь через нативный диалог. IPC
  `opencode_launch` игнорирует `base_url` и `allow_insecure_http`.
- Настройки: «Браузер», «Данные приложения» (`fp_home` из `app_info`, предупреждение о токенах), диагностика;
  «Сервисы» запускают фоновую `auth` с ручной проверкой.

Данные (`FP_HOME`): `.env`, `secrets/`, `state/`, runtime; не пересылайте их.

## IPC и права

Контракт и коды ошибок: [desktop-contract.md](desktop-contract.md). Envelope
`{schema_version:1, ok, command, data|error, warnings}`.

`gateway_status` не берёт lifecycle-lock и не даёт `state_busy`; start/stop/restart сериализуются. Origin подтверждён
только при `status.up == true` или успешном start/restart и сбрасывается при stop, полном status не-up/ошибке и сбое
разбора origin. Фоновые задачи (`auth`/`browser_download`/`browser_deps`/`opencode_install`) работают деревом процессов;
restart/cancel/выход останавливают дерево и ждут reap. `download_progress` читает `FP_HOME/state/download.json` без ctl;
`pick_executable` открывает диалог из Rust (`.exe` фильтр только Windows); `open_ui` создаёт новое `main-<n>` с
capability на метку, `show_launcher` возвращает свежее локальное окно.

Права: локальная capability `launcher` (`local: true`, `windows: ["main*"]`) даёт `allow-*` 28 команд для меток
`main*`; JS-прав shell/fs/dialog/opener нет. Новое удалённое окно получает capability только с 25 командами `/ui` (без
`settings_set`, `open_ui`, `auth_login_state`) для точного `http://127.0.0.1:<port>`/`localhost:<port>` и уникальной
метки; старое окно закрывается/уничтожается. Capability в памяти до перезапуска, но привязана к закрытой метке.

## Безопасность

- Только loopback; ключи/токены/cookies не показываются, не логируются и не попадают в команды/диалоги.
- CSP лаунчера и `/ui`: `connect-src 'self' ipc: http://ipc.localhost`; без `unsafe-inline`/`unsafe-eval`.
- Нет shell/fs-плагинов: файлы, терминал и ссылки открывает Rust; новые окна запрещены.
- Zip runtime валидируется; `pick_executable` выбирает только файл; капча и вход вручную.

## Сборка и проверки

```bash
uv run python packaging/desktop/build_runtime.py --force
mkdir -p src-tauri/runtime && cp packaging/desktop/dist/linux-x64/runtime.zip src-tauri/runtime/runtime.zip
(cd src-tauri && cargo test --locked && npx --yes @tauri-apps/cli@2.13.1 build)
uv run pytest -q tests/test_desktop_ui.py tests/test_runtime_layout.py
```

`src-tauri/runtime/runtime.zip` и `src-tauri/target/` gitignored; CI `desktop-appimage` (`ubuntu-22.04`, webkit2gtk-4.1,
libfuse2) собирает runtime, гоняет `cargo test --locked`, собирает AppImage, печатает размер/SHA-256; WSL: те же
Linux-зависимости и Node.

## Известные ограничения

- Windows NSIS и подпись - 3c; сейчас `appimage` и локальная сборка.
- AppImage требует FUSE2 (`libfuse2`); в CI без дисплея GUI не проверяется (xvfb не установлен).
- Трея нет; закрытие окна завершает приложение, шлюз остаётся.
