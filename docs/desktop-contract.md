# Desktop-контракт `freeproxy-ctl`

`freeproxy-ctl` - машинный JSON-интерфейс desktop: один ASCII-safe JSON в stdout, stderr пуст; ошибки аргументов тоже JSON.

## Оболочка

Успех:

```json
{"schema_version":1,"ok":true,"command":"status","data":{},"warnings":[]}
```

Ошибка:

```json
{"schema_version":1,"ok":false,"command":"start","error":{"code":"start_timeout","message":"...","hint":null,"details":{}}}
```

Поля: `schema_version` (`1`), `ok`, `command` (`status`, `auth login`, ...), `data`/`error` (`code`, `message`, `hint`, `details`), `warnings`.
Коды: `0` - даже при плохом состоянии (шлюз не запущен, doctor ERROR, check не прошёл); `1` - ошибка; `2` - аргументы; `130` - `Ctrl+C`/SIGTERM.

Секреты (ключи, токены, cookies, пароли, `.env`) не выводятся. Env, `.env`, userinfo, `config/providers.json` (`${VAR:-default}`) -> `<redacted>`; `sk-`, `Bearer`, заголовки, пути чистятся в `data` (ID целы; глубина >64 -> `null`, warning/`details.truncated`); ошибки/warnings -
длинные токены. Пути `data` - `safe_path`, текст - `[path]`; userinfo удаляется. Секреты с 4 символов; `localhost` цел; placeholder/`local` (`FREEPROXY_API_KEY`) пропускаются. `--help` - JSON `command:"help"`. `logs`: хвост 256 KiB/200x1000 (частичная первая строка режется),
symlink/junction/не-файл отклоняются; ID целы.

## Команды

|Команда|Аргументы|Данные и поведение|
|---|---|---|
|`status`|`--no-network`, `--allow-insecure-http`|`freeproxy-status --json`; недоступный шлюз - `ok:true`. `gateway.pid` - живой шлюз (cmdline), иначе `stale_pid`; origin по умолчанию (не remote `--base-url`); `gateway.paused` - bool `/health`, `false` для доступного JSON без bool, `null` при недоступности/`--no-network`.|
|`start`|`--timeout`, `--lock-timeout`, `--allow-insecure-http`, `--force`|`freeproxy-up` без браузера/вопросов/OpenCode; живой шлюз переиспользуется. `--force` пропускает doctor ERROR, иначе `start_blocked`. `data`: `pid`, `origin`, `action` (`started`/`reused`), `readiness` (`ready`, `providers`, `provider_count`).|
|`stop`|`--lock-timeout`|`freeproxy-down`. Не запущен/stale PID - `0`, `stopped:false`. Остановка - `running:false`, `stopped:true`, `was_running:true`. Чужой PID - `stop_refused`.|
|`restart`|`--timeout`, `--lock-timeout`, `--allow-insecure-http`, `--force`|Сначала `stop`, затем `start` (`--force` в `start`); ошибка stop - без start.|
|`doctor`|`--no-network`, `--allow-insecure-http`|Как `freeproxy-doctor --json`; ERROR не меняет код.|
|`check`|`--base-url`, `--model`, `--timeout`, `--no-chat`, `--allow-insecure-http`|Как `freeproxy-check --json`; провал в `data`, код `0`.|
|`models`|`--no-network`, `--provider`, `--allow-insecure-http`|Как `freeproxy-models --json`; ошибка - `models_error`.|
|`logs`|`-n/--lines` 1..200 (100)|Хвост `gateway.log` (≤200x1000). Нет файла - `ok:true`, `exists:false`, warning.|
|`settings get`||`state/desktop.json` в state (`FP_HOME/state`, `FP_STATE_DIR`). Схема: `schema_version:1`, `wizard_completed` bool, `wizard_step` 1..5, `default_provider` `[A-Za-z0-9._-]{1,64}`\|null, `opencode_path` абс. строка ≤4096 без NUL\|null. UTF-8 BOM ок; нет - defaults; лишние ключи игнорируются; битый JSON/схема/типы, link/junction/предок, не-файл, >64 KiB - `settings_error`. Атомарно, 0600 (POSIX), запись ≤64 KiB; чтение lock не создаёт; RMW `desktop.lock`. `opencode_path` в `settings get/set` - `ExecutablePath` (не `[path]`, секреты/userinfo чистятся). `data`: `{path, settings}`.|
|`settings set`|`--wizard-completed true\|false`, `--wizard-step N`, `--default-provider <id\|null>`, `--opencode-path <path\|null>`|Частично (`null` очищает), под `desktop.lock`, `{path, settings}`; `wizard_step` - явно или сохранённое значение. Невалидно - `settings_error` (`1`), аргументы - `usage_error` (`2`).|
|`wizard state`||Read-only без lock-файла `{completed, step, provider, env_exists, client_key_configured, auth_configured, browser_ready, opencode_found}`. `step`: `5` при `completed`; сохранённый только из валидного файла с `wizard_step`, иначе эвристика 1/2/3/4/5 (env/ключ, auth, браузер `.env`+env, OpenCode, готово).|
|`auth status`||`auth`: пути, наличие, длины, сроки.|
|`auth login`|`<provider>` или `all`|Браузерный вход без вопросов (`confirm=None`); GUI = подтверждение, captcha/WAF вручную. `all` = `deepseek`, `qwen`, `glm`; ручные (`yandex`) - `interactive_required`.|
|`verify list`|`--provider`, `--base-url`, `--allow-insecure-http`|Сессии admin API; недоступен - `ok:true`, `available:false`, `error`.|
|`opencode status`|`--no-probe` (без исполнения)|`opencode.jsonc`/плагин, `base_url`, ключ, `found`, `binary`, `source` (`manual|managed|path`), версия (`--version`, 5 с, вывод ≤4096). Выбор общий с UI (settings `opencode_path` без symlink/junction, `<data>/opencode/<version>`, PATH); плохой путь - warning.|
|`opencode release-info`||HTTPS GET `https://opencode.ai/update/api/latest/cli/opencode` (ответ ≤64 KiB): `{version, asset, url, sha256, size, install_dir, installed, installed_version}`. Linux x64 glibc `opencode-linux-x64.tar.gz`, Windows x64 `opencode-windows-x64.zip`; без AVX2 `*-baseline.*` (`/proc/cpuinfo`/Windows feature 40; иначе обычный). https/allowlist, sha256 64 hex, size>0; ошибка `opencode_release_failed`.|
|`opencode install`||Перечитывает метаданные, temp в `<data>/opencode` (512 MiB), raw bytes, sha256+size (`opencode_checksum_failed`), сеть/HTTP - `opencode_download_failed`; tar.gz `opencode`/`package/bin/opencode` или zip `opencode.exe`, ≤1024 членов и ≤512 MiB распаковки, без ссылок/traversal, атомарно в `<data>/opencode/<version>/opencode(.exe)` (0755), `current.json`. Без configure; `state/download.json` (запись ~0.2 с, финал точный), OS-lock `download.lock` (`download_busy`: `another download is already running.`), `Ctrl+C`/cancel чистят temp и пишут `cancelled`/`failed` (`download_cancelled`), ФС/архив - `opencode_install_failed`.|
|`opencode set-path`|`<path>`, `clear-path`|Абсолютный существующий исполняемый файл без symlink/junction (не каталог), `--version`, хранит canonical `opencode_path` и перепроверяет при запуске; ответ - status; невалидно - `opencode_invalid_binary`. `clear-path` — null, `--no-probe` без запуска.|
|`opencode configure`|`--force`|Пишет `opencode.jsonc` (из примера; `baseURL` gateway) и плагин `freeproxy-sticky`; без OpenCode/TTY. Частичная ошибка: `error.details.written`.|
|`opencode launch-plan`|`--base-url`, `--model`, `--no-standalone`, `--allow-insecure-http`|`dry-run`: `command`, `binary`, `args`; поля (`ExecutablePath`, без секретов/userinfo): `python` (abs), `module` (`freeproxy.opencode`), `launcher` (`freeproxy-opencode`), `launcher_module`, `launcher_args`, `cwd`/`workspace` (abs), `portable`, `tty_required:true`, `non_tty_flag:"--allow-non-tty"`, `env_vars` (имена), `client_key`, `base_url`, `notes`. GUI: `python -I -m freeproxy.opencode --allow-non-tty <launcher_args>`, cwd=workspace, `FP_HOME=workspace` только при portable, иначе наследуется; без флага TTY.|
|`opencode launch`|`--base-url`, `--model`, `--no-standalone`, `--allow-insecure-http`|План, затем терминал (argv, без shell): Linux `xdg-terminal-exec`/`x-terminal-emulator`/`gnome-terminal`/`ptyxis`/`konsole`/`xfce4-terminal`/`alacritty`/`foot`/`kitty`; Windows `wt.exe`/`powershell.exe` (`CREATE_NEW_CONSOLE`); cwd=workspace, `FP_HOME=workspace` только при portable; env allowlist без `FP_API_KEYS`/`FP_ADMIN_API_KEY`/`GIGA_*`/`YANDEX_*`/`FREEPROXY_API_KEY`/proxy. `{opened:true, terminal}` или `{opened:false, fallback_command, reason}` (fallback с `-I` и условным `FP_HOME`); ошибка `opencode_launch_failed`.|
|`download status`/`cancel`||`state/download.json` (`kind`, `state`, `downloaded_bytes`, `total_bytes` - int|null; нет - idle; не файл/state не каталог - `state_error`); `cancel` атомарно заменяет файл флага (symlink/не-файл отклоняются) между чанками.|
|`browser status`||Read-only `{available, channel, version}` (`doctor.browser_readiness` с `.env`+process env; `version` - Playwright Chromium или null); без запуска/путей.|
|`browser download`||`[python,-I,-m,playwright,install,chromium]` с минимальным env (секреты/proxy отброшены, `PLAYWRIGHT_BROWSERS_PATH` из `.env`/process env, process env важнее); процесс в отдельной group/session, ошибка/cancel/timeout/SIGTERM убивают дерево (POSIX killpg, при SIGTERM force-kill и `cancelled`; Windows Job Object/`%SystemRoot%\System32\taskkill.exe` `/T /F` fallback), вывод инкрементальный (лимиты строк/очереди), таймаут 30 мин. Прогресс в `state/download.json` kind `browser` (`downloading` -> `done`/`failed`/`cancelled`; запись ~0.2 с, финал точный); частичные файлы - Playwright; `download_busy`/`download_cancelled`/`browser_download_failed`; успех `{installed:true, available, channel}`, недоступность после exit 0 - warning.|
|`browser deps-check`||Debian/Ubuntu с непустым `/etc/os-release` (`ID`/`ID_LIKE`) + `apt-get`: read-only `[python,-I,-m,playwright,install-deps,--dry-run,chromium]` без root; `{supported, packages, manual_command}` (имена `^[a-z0-9][a-z0-9+.-]*$`, лимит числа/длины; `manual_command` - `sudo apt-get install...`/`playwright install-deps`); non-Linux - `supported:false`, `manual_command:null`; Linux без Debian/Ubuntu/os-release/apt-get - `supported:false` + playwright manual; ошибка `browser_deps_failed`.|
|`browser deps-install`||Те же validated packages, непустой Debian/Ubuntu os-release и root-owned `/usr/bin/pkexec`/`/usr/bin/apt-get` (без PATH/`shutil.which`): `[pkexec, --, apt-get, install, -y, --no-install-recommends, <pkgs>]` в минимальном env без секретов; нет пакетов - no-op `{installed:false, supported:true}`; успех `{installed:true, supported:true}`, отказ - `browser_deps_failed`; без tools/os-release/другой дистрибутив - `{supported:false, manual_command}`.|
|`init`||Шаблон до `.env`; иначе `init_failed` (`1`), `.env` нет. Затем `.env`, атомарный конфиг; новый loopback `.env` без админ-ключа (`FP_LOCAL_UI=1`), кроме process env `FP_LOCAL_UI` false или непустого `FP_ADMIN_API_KEY` (ключ остаётся), старый хранит; ошибка удаляет `.env`; `details`: `env_created`, `env_removed`, `config_exists`, `providers_file`.|

## Ошибки и конкурентность

Коды: `usage_error`, `insecure_http` (код `2`); `start_timeout`, `start_blocked`, `port_in_use`, `start_conflict`, `start_failed`; `stop_refused`, `stop_failed`; `restart_stop_failed`; `state_error`, `state_busy`; `init_failed`; `logs_unavailable`; `models_error`;
`invalid_gateway_url`; `auth_failed`, `interactive_required`; `opencode_error`, `opencode_release_failed`, `opencode_checksum_failed`, `opencode_download_failed`, `opencode_install_failed`, `opencode_invalid_binary`, `opencode_launch_failed`, `download_busy`,
`download_cancelled`,
`browser_download_failed`, `browser_deps_failed`; `settings_error`; `verify_failed`; `internal_error`; `interrupted` (`130`).

`start`, `stop`, `restart`, `freeproxy-up`/`-down` сериализуются на `gateway.lock` (рядом `gateway.pid`/`gateway.log`); таймаут - `state_busy` (`1`). `--lock-timeout` только у `freeproxy-ctl` (людям 120 с); `--dry-run` лок не открывает. Каталог - 0700 (POSIX); link/junction ниже
workspace/app home отклоняются. `start` - `UpError.code` (`start_timeout`/`start_blocked`/`port_in_use`/`start_conflict`/`insecure_http`), иначе `start_failed`. Загрузки сериализуются OS-lock на fd (файл не удаляется); `settings set`/`opencode set-path` - `desktop.lock`.
