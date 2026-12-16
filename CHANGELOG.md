# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release process is described in [docs/release.md](docs/release.md).

<!-- Compare links are added after the first v0.1.0 tag is published. -->

## [Unreleased]

### Changed

- Provider metadata and release documentation now cover all supported providers
  and define the version, CHANGELOG and portable-snapshot process.
- GigaChat and egress proxy TLS trust is now an `ssl.SSLContext` built from
  `GIGA_CA_BUNDLE` (`ssl.create_default_context(cafile=...)`) instead of the
  deprecated httpx `verify=<str>` path; a missing, unreadable or unloadable CA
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

### Fixed

- `provider_not_configured` (missing or unreadable token/credentials) is now
  non-parkable: the request does not wait `FP_VERIFICATION_HOLD_SECONDS` (90 s)
  or open a HITL session, but immediately falls back to the next alias target
  or returns `503` without a session (#212).
- Qwen browser/Playwright startup failures now return `503
  browser_unavailable` with the `uv run playwright install chromium` hint
  instead of a raw exception, without leaking exception text or profile paths
  and without parking the request (#212).
- `freeproxy-up` no longer reports `FreeProxyAPI ready` without an authorized
  provider: it prints `FreeProxyAPI started, but no provider is authorized
  yet`, `next: uv run freeproxy-auth login deepseek` and the `FP_API_KEYS in
  .env` reminder (#212).
- `freeproxy-down` process and port-owner lookup now also works on macOS
  through `ps`/`lsof` fallbacks; `freeproxy-doctor` performs a real short
  browser startup probe instead of only checking browser paths/cache, and the
  missing `config/providers.json` error suggests running from the project root
  (#212).
- `freeproxy-check --timeout` now rejects `nan`, `inf` and overflowing values
  such as `1e400` with exit 2 instead of running an unbounded or undefined
  probe (#187).
- `freeproxy`, `freeproxy-check`, `freeproxy-verify` and `freeproxy-opencode`
  now report invalid `FP_HOST`/`FP_PORT` values and missing providers files as
  a short configuration error instead of a Python traceback (#194).
- Non-stream 2xx responses with invalid JSON, a non-object payload or an
  oversized body now fall back to the next alias target instead of failing on
  the first provider (#193).
- `freeproxy-auth status`, `freeproxy-status` and `freeproxy-doctor` no longer
  crash when a JWT expiry or a stored `expires_at` is non-finite, a millisecond
  timestamp or absurdly large (#196).
- `scripts/smoke.py` now validates the chat reply (`gateway-ok`), the SSE
  `data: [DONE]` marker and error frames instead of trusting HTTP 200 alone,
  and exits 1 on wrong or truncated content (#186).
- `Retry-After` parsing no longer raises on absurd HTTP-dates or huge
  delta-seconds, and an upstream 429 now opens the provider breaker for at most
  one hour instead of years (#192).
- `scripts/run_upstreams.py` now exits with the child `freeproxy` status code,
  so a configuration error or a busy port is no longer reported as a successful
  start (#185).
- `scripts/sync_wiki.py` now reports a missing `--source` directory or a
  reserved wiki page name as `error: ...` with exit code 1 instead of a
  traceback (#189).

### Security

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
