# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release process is described in [CONTRIBUTING.md](CONTRIBUTING.md#releases).

<!-- Compare links are added after the first v0.1.0 tag is published. -->

## [Unreleased]

### Changed

- Provider metadata and release documentation now cover all supported providers
  and define the version, CHANGELOG and portable-snapshot process.
- GigaChat and egress proxy TLS trust now use an `ssl.SSLContext` built from
  `GIGA_CA_BUNDLE` (`ssl.create_default_context(cafile=...)`) instead of the
  deprecated httpx `verify=<str>` path. A missing, unreadable or unloadable CA
  bundle stays fail-closed with `verify=True`, and `scripts/check_upstreams.py`
  reports `native giga` as `FAIL` for an unloadable PEM (#154).
- CI now also type-checks the Windows code paths with `mypy --platform win32`
  against a dedicated `mypy-baseline-win32.txt`, and the Linux baseline no
  longer records the Windows-only `ctypes.WinDLL`/`get_last_error` errors after
  those lookups became platform-neutral (#231).

### Fixed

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
