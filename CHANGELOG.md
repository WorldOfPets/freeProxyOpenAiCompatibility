# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release process is described in [CONTRIBUTING.md](CONTRIBUTING.md#releases).

<!-- Compare links are added after the first v0.1.0 tag is published. -->

## [Unreleased]

### Added

- Desktop Windows release (#213): NSIS per-user installer in
  `%LOCALAPPDATA%\FreeProxyAPI` (WebView2 bootstrapper, delete-data uninstall
  hook), desktop data in `%LOCALAPPDATA%\FreeProxyAPI\data` (no migration;
  never shipped), handle-based `restrict-acl.ps1` ACL setup (reparse/alias
  checks; each run repairs root and children; markers (read-only too) recreated;
  temp copies get private DACL; `venv`/`uv-cache` hard links copied (attributes,
  creation/mtime; last access may change on read), outside links untouched;
  other hard links/unopenable
  children fail closed before root ACL write; uv copy link mode; concurrent
  replacement outside guarantee),
  `delete-app-data.ps1` stops processes (timeout after first kill), retried
  deletion, CI silent-install/delete-data, ACL SID checks, AppImage/NSIS,
  SmartScreen note, `SHA256SUMS`, xvfb check, screenshots, docs.
- Sticky chat for OpenCode sessions: shipped `config/providers.json` and
  `config/providers.docker.json` enable `chat_reuse` for native `deepseek`,
  `freeproxy-opencode` installs a managed `.opencode/plugins/freeproxy-sticky/index.ts`
  plugin that pins the primary session with `X-Agent-Session` and marks
  auxiliary requests `X-FreeProxy-Stateless: 1`, anonymous clients may opt in
  with an explicit session header, and the new client-only
  `X-FreeProxy-Stateless` header forces a stateless request (never forwarded
  upstream); the sticky-chat store is process-local, so run a single gateway
  worker (#249).

### Changed

- Desktop launcher and `/ui` follow-ups for #213: layout stability checks for the launcher gateway states, desktop `/ui` gateway block, home sections and OpenCode launch fallback, launcher checks at 768x900 and 1440x900, an optional browser wizard step (step 3 «Настроить браузер» only when login is not configured and the browser is missing; configured login keeps «Вход выполнен.» / «Дальше» (neutral copy and secondary «Настроить браузер» only when the browser is missing; with a found browser, normal copy and «Открыть браузер ещё раз»); «Пропустить настройку браузера» / «Продолжить без браузера» with a Qwen/service-login warning), and a `/ui` readiness line backed by `GET /ui/api/readiness` (`/health`, `/readyz`, single-flight cooldown for `?force=1`, refresh on pause/resume).
- The local `/ui` console is redesigned: dark theme by default with a light toggle in
  Settings, a 232px sidebar with the gateway block, client-rendered ES modules under
  `static/ui/`, new `/ui/settings`, `/ui/auth` redirecting to `/ui/providers`, full-screen
  Chat with safe fenced-code markdown, stop/restore, `chat_reuse` hints, and new read/action
  UI endpoints (`provider check`, `opencode status`, read-only verifications, `browser`
  readiness) (#213).
- Provider metadata and release documentation now cover all supported providers
  and define the version, CHANGELOG and portable-snapshot process.
- GigaChat and egress proxy TLS trust now use an `ssl.SSLContext` built from
  `GIGA_CA_BUNDLE` (`ssl.create_default_context(cafile=...)`) instead of the
  deprecated httpx `verify=<str>` path. A missing, unreadable or unloadable CA
  bundle stays fail-closed with `verify=True`, and `scripts/check_upstreams.py`
  reports `native giga` as `FAIL` for an unloadable PEM (#154).
- Shipped aliases now start with DeepSeek (`auto`/`fast`/`coding`) and put Qwen
  before GLM in `reasoning`; OpenCode model labels, examples and docs follow
  the new order (issue #212).
- `freeproxy-auth login all` now authorizes only DeepSeek, Qwen and GLM (also
  with `--headless`); Arena and Yandex require explicit `login arena` /
  `login yandex`, and first-login hints suggest `login deepseek` (#212).
- `docs/getting-started.md` is rewritten around a five-minute first run
  (`uv sync`, one provider login, `freeproxy-up`, check, agent setup) with
  manual Windows/Linux steps moved to an appendix (#212).
- CI now runs the test suite on macOS in a separate `test-macos` job; portable
  archives are still built only for Windows and Linux (#212).
- `freeproxy-up` keeps fresh and empty-admin loopback installs keyless by
  default (clearing a just-generated `FP_ADMIN_API_KEY`, setting
  `FP_LOCAL_UI=1`, and opening `http://127.0.0.1:8080/ui` after a successful
  start). An existing real `FP_ADMIN_API_KEY` is preserved unless the explicit
  `--keyless-ui` flag is passed, which clears it with a backup, sets
  `FP_LOCAL_UI=1`, and still enforces the loopback/process-environment safety
  refusals and `--force` rules; `--force-env` with an existing real admin key
  rotates it to a new generated key and keeps admin protection (keyless UI is
  not enabled), so clearing still requires `--keyless-ui`. The former
  `--local-ui` flag is no longer accepted. On a non-loopback/trusted-proxy host
  the default run warns and leaves admin settings unchanged instead of enabling
  keyless UI, a non-empty process-environment `FP_ADMIN_API_KEY` keeps the
  gateway protected without changing `.env` admin settings, and an explicitly
  false process `FP_LOCAL_UI` prevents enabling keyless UI (#212).
- `freeproxy-auth` now accepts `--browser playwright` (and
  `FP_AUTH_BROWSER_CHANNEL=playwright`, with `bundled` as an env alias) to
  launch the bundled Chromium through Playwright and skip the system Google
  Chrome (`uv run playwright install chromium` is required); `--browser
  chromium` still only prefers a system Chromium. The automation browser may
  not pass Qwen Access Verification or captcha, so use this mode deliberately
  (#212).
- Assistant replies in the chat render safe basic markdown (`**`/`__` bold and
  `*`/`_` italic, including nested/`***` combinations) without interpreting HTML or
  links; user text is not formatted, and copy/history keep the original text (#212).
- CI now also type-checks the Windows code paths with `mypy --platform win32`
  against a dedicated `mypy-baseline-win32.txt`, and the Linux baseline no
  longer records the Windows-only `ctypes.WinDLL`/`get_last_error` errors after
  those lookups became platform-neutral (#231).

### Fixed

- `LogBuffer` no longer deadlocks or runs user finalizers under its lock when
  log formatting, GC finalizers, or eviction finalizers re-enter logging
  (`add`/`page`/`snapshot`), keeps `seq`/ring order and gap-free cursors, and
  caps recursive `LogBufferHandler` emits (#260).
- Desktop launcher browser step and Settings no longer block a found
  Chrome/Chromium with Playwright-only system packages and call
  `browser_deps_check` only when no browser is available (including
  `finishDownloadSuccess` and rechecks); unsupported dependency checks or
  installs show the manual `playwright install-deps` command for terminal use
  and retry instead of looping, stale manual fallback is cleared on browser/deps
  errors, and a browser found during install wins with correct status/message;
  the download action stays disabled while dependencies install, text describes
  the Playwright cache, and manual fallback lives in `sessionStorage` for 10
  minutes across step/panel re-entry (cleared on found browser, empty packages
  or errors). Playwright fixtures use ctl command names and real manual commands
  (#256, #258).
- `provider_not_configured` (missing or unreadable token/credentials) is now
  non-parkable: the request does not wait `FP_VERIFICATION_HOLD_SECONDS` (90 s)
  or open a HITL session, but immediately falls back to the next alias target
  or returns `503` without a session (#212).
- Qwen browser/Playwright startup failures now return `503
  browser_unavailable` with the `uv run playwright install chromium` hint
  instead of a raw exception, without leaking exception text or profile paths
  and without parking the request (#212).
- `freeproxy-auth login qwen` now reports a clear occupied-profile error with
  the holding PID and a `freeproxy-down`/`login`/`freeproxy-up` hint instead of
  a raw `ProcessSingleton`/`SingletonLock: File exists` failure, and stale lock
  files left by a dead process are cleaned automatically (#212).
- `freeproxy-up` no longer reports `FreeProxyAPI ready` without an authorized
  provider: it prints `FreeProxyAPI started, but no provider is authorized
  yet`, `next: uv run freeproxy-auth login deepseek` and the `FP_API_KEYS in
  .env` reminder (#212).
- Second review of the first-run UX fixes: `freeproxy-down` verifies `ps comm`
  before signalling a macOS fallback PID and refuses foreign processes,
  `browser_lock` distinguishes Chrome from the gateway profile, `auth.capture`
  falls back when the configured browser is not executable, browser channel
  validation covers `--browser playwright` values, Windows symlink checks
  skip unsupported probes, the browser probe uses a sanitized environment,
  chat markdown formatting is recursion-limited, and login/doctor hints
  recommend DeepSeek instead of GLM. Follow-up: `freeproxy-down` checks the
  real macOS executable via `ps -o comm=` (`python*`/`freeproxy`) so
  `tail`/`git`/`cat` arguments mentioning `freeproxy` are not killed;
  `browser_lock` classifies Chrome/Chromium versus gateway owners and cleans
  stale dead/huge-PID/zombie/reused-PID locks with a TOCTOU PID re-check
  (malformed locks are ignored without deletion);
  `auth.capture` ignores missing/non-executable directory overrides and falls
  back; `FP_AUTH_BROWSER_CHANNEL` is validated at runtime
  (`chrome`/`chromium`/`playwright`/`bundled`, otherwise a value error) and
  doctor warns about unknown channels and invalid `FP_AUTH_CHROME_PATH`
  overrides (`ignored, runtime falls back...`); the browser probe uses an
  allowlisted environment without inherited `FP_*`/`GIGA_*`/proxy secrets and
  kills its process tree on timeout or `KeyboardInterrupt` (#212, #235).
- `freeproxy-down` process and port-owner lookup now also works on macOS
  through `ps`/`lsof` fallbacks; `freeproxy-doctor` performs a real short
  browser startup probe instead of only checking browser paths/cache, and the
  missing `config/providers.json` error suggests running from the project root
  (#212).
- `/v1/responses` streaming now flushes a final `data:` frame that arrives
  without a trailing newline, preserves the upstream message/code of a final
  unterminated error frame, stops at the first error in a multi-frame chunk,
  and treats flat `event: error` SSE frames as provider failures for metrics
  and the breaker instead of leaving them at zero or duplicating error events
  (#216).
- Portable launchers no longer export `FP_PROVIDERS_FILE`,
  `FP_AUTH_STORE_PATH` or `FP_AUTH_BROWSER_DIR` defaults that shadow the
  portable `.env`, `PLAYWRIGHT_BROWSERS_PATH` from `.env` is honored instead of
  being replaced by the bundled default, and a blank `FP_PROVIDERS_FILE` now
  resolves to the default registry path (#223).
- `freeproxy-doctor` now uses the same Windows-safe port probe as
  `freeproxy-up` and the initializer, so a held port is no longer reported as
  free (#224).
- `freeproxy-check --timeout` now rejects `nan`, `inf` and overflowing values
  such as `1e400` with exit 2 instead of running an unbounded or undefined
  probe (#187).
- `freeproxy`, `freeproxy-check`, `freeproxy-verify` and `freeproxy-opencode`
  now report invalid `FP_HOST`/`FP_PORT` values and missing providers files as
  a short configuration error instead of a Python traceback (#194).
- Non-stream 2xx responses with invalid JSON, a non-object payload or an
  oversized body now fall back to the next alias target instead of failing on
  the first provider (#193).
- Non-stream 2xx responses containing `NaN`/`Infinity`, overflowing floats or
  lone surrogates, and bodies without a completion (such as `{"status":"ok"}` or
  empty `choices`), now fall back to the next alias target and surface 502
  instead of 500. Unrenderable upstream error bodies keep the generic 4xx error
  instead of crashing (#214).
- Native Arena streams that end without a terminal frame (`[DONE]`, `ad:` or a
  finish_reason chunk) now fail with `stream_incomplete` instead of reporting a
  normal `stop` completion (#215).
- `freeproxy-auth status`, `freeproxy-status` and `freeproxy-doctor` no longer
  crash when a JWT expiry or a stored `expires_at` is non-finite, a millisecond
  timestamp or absurdly large (#196).
- `scripts/smoke.py` now validates the chat reply (`gateway-ok`), the SSE
  `data: [DONE]` marker and error frames instead of trusting HTTP 200 alone, and
  exits 1 on wrong or truncated content (#186).
- `Retry-After` parsing no longer raises on absurd HTTP-dates or huge
  delta-seconds, and an upstream 429 now opens the provider breaker for at most
  one hour instead of years (#192).
- `scripts/run_upstreams.py` now exits with the child `freeproxy` status code,
  so a configuration error or a busy port is no longer reported as a successful
  start (#185).
- `scripts/sync_wiki.py` now reports a missing `--source` directory or a
  reserved wiki page name as `error: ...` with exit code 1 instead of a
  traceback (#189).
- Image detection now scans every message and content part instead of failing
  closed after 20,000 nodes, so large text-only chats reach text providers while
  images later in the payload are still detected (#217).
- PIDs read from `gateway.pid` are bounded to 2**31-1 (POSIX pid_t maximum,
  safe Windows DWORD value) and `freeproxy-down` treats corrupt or huge values
  as stale instead of crashing with `OverflowError` or wrapping the Windows PID
  argument (#225).
- `freeproxy-doctor` now points to the real `uv run freeproxy-ca install`
  command instead of `freeproxy ca install` (#226).
- `freeproxy-ca remove --dry-run --json` now includes the planned `would_remove`
  paths while keeping `removed` empty and files untouched (#227).
- `freeproxy-init --check` on Windows no longer reports OK from the unreliable
  `os.access` write check; write access is reported as unverified (WARN)
  because `--check` must not create probe files (#228).
- `packaging/smoke_portable.py` now reports ZIP path traversal and unsafe tar
  members as `error: ...` with exit code 1 instead of a traceback (#229).
- Portable documentation and the browser archive README now match the shipped
  layout: the browser archive keeps `ms-playwright/` at the archive root, while
  `install-browser` on the core archive installs it under `FP_HOME` (#230).

### Security

- Plaintext HTTP key transport is refused unless explicitly allowed:
  `--allow-insecure-http` in CLIs, `allow_insecure_http: true` in provider
  configs, and `GIGA_ALLOW_INSECURE_HTTP=true` for GigaChat `http://` URLs;
  loopback HTTP warns without printing keys (#222).
- The plaintext-HTTP client-key guard now also covers `freeproxy-opencode`
  (error and exit 1 before gateway probes or config writes, including
  `--dry-run`) and `scripts/smoke.py` (`FAIL` and exit 1 before requests). Both
  accept `--allow-insecure-http` and warn on loopback HTTP without printing key
  values; the OpenCode launcher also checks `baseURL` values for providers that
  receive `FREEPROXY_API_KEY` in local, global user and existing system OpenCode
  configs (`opencode.jsonc`, `.opencode/opencode.json(c)`, `opencode.json`,
  `$XDG_CONFIG_HOME`/`~/.config/opencode`, `/etc/opencode`), rejects invalid or
  overly nested JSONC before probes or writes, emits warnings before probes or
  writes, and skips duplicate warnings from `freeproxy-up` (#246).
- `freeproxy-auth export` now validates Qwen account IDs from the untrusted
  `FreeQwenApi/session/tokens.json`, regenerates unsafe IDs while preserving
  their records, drops non-object records with a `tokens.json.bak-*` backup, and
  refuses to write Qwen account credentials (`token.txt`/`cookies.json`) outside
  `session/accounts` (including through symlinks or junctions).

## [0.1.0] - 2026-12-11

### Added

- OpenAI-compatible gateway with `/v1/chat/completions`, `/v1/responses`,
  streaming, tools, model aliases and fallback routing.
- Native GLM, Qwen and DeepSeek web-chat providers; GigaChat and YandexGPT HTTP
  providers; experimental opt-in Arena provider and demo Pollinations.
- Local `/ui` console, provider auth store, verification flow, egress proxy,
  rate-limit profiles and health/readiness endpoints.
- Portable Windows/Linux archives, CycloneDX SBOMs, checksums and release
  automation.
