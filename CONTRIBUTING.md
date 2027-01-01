# Contributing to FreeProxyAPI

FreeProxyAPI: Python 3.12 / FastAPI proxy, one OpenAI-compatible API over GLM, Qwen, DeepSeek web chats; all native in-process.

## Prerequisites

- Python **3.12+**, [uv](https://docs.astral.sh/uv/).
- Google Chrome/Chromium for browser auth; `uv run playwright install chromium` if no system Chrome, and it is required for `--browser playwright` / `FP_AUTH_BROWSER_CHANNEL=playwright` (bundled Chromium). Unit tests need no browser; never launch Playwright.

## Setup

```bash
uv sync
uv run playwright install chromium  # optional with system Chrome; needed for --browser playwright
```

Full reference: [docs/installation.md](docs/installation.md). Env/config: [docs/configuration.md](docs/configuration.md).

## Checks before opening a PR

```bash
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_docs_links.py
uv run python scripts/check_docs_structure.py
uv run python scripts/check_env_docs.py
uv run python scripts/check_docs_budget.py
uv run mypy src/freeproxy --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run mypy src/freeproxy --platform win32 --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline-win32.txt
uv run pytest -q
uv run pytest -q --cov=freeproxy --cov-report=term-missing --cov-fail-under=85
```

CI runs the same checks on Linux/Windows, runs `pytest -q` on macOS in the dedicated `test-macos` job (`macos-15-intel`), and builds/smoke-tests portable archives on Linux/Windows only.

Docs checks: `check_docs_structure.py` requires one H1 per `docs/**/*.md`, an intro before the first H2, prose lines ≤300
characters (tables/fenced code excluded), and every doc reachable from `README.md`; `check_docs_links.py` validates relative
links and heading anchors; `check_env_docs.py` keeps `.env.example` and `docs/configuration.md` env lists in sync;
`check_docs_budget.py` enforces word budgets: `docs/**/*.md` ≤39 000, `README+CONTRIBUTING+docs` ≤41 100, first-party docs ≤46 100.
When over budget, trim docs first; raise limits only deliberately.

## Type checking

`mypy` covers `src/freeproxy` in the Linux-runner `Type check` CI job for two platform targets: default Linux
(`platform = "linux"` in `pyproject.toml`, `mypy-baseline.txt`) and `--platform win32` for Windows code paths
(`mypy-baseline-win32.txt`). Both are `mypy-baseline` ratchets. Run:

```bash
uv run mypy src/freeproxy --no-color-output \
  | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run mypy src/freeproxy --platform win32 --no-color-output \
  | uv run mypy-baseline filter --baseline-path mypy-baseline-win32.txt
```

`filter` hides recorded errors, fails on new (`new:` > 0) or resolved (`fixed:` > 0); exit code new + fixed, cap 100.
The Linux typeshed lacks Windows-only APIs (e.g. `msvcrt.locking`), while win32 typeshed lacks POSIX-only APIs
(e.g. `fcntl.flock`, `os.fchmod`), so each target has its own baseline; the Linux baseline uses no flag
(`platform = "linux"` from `pyproject.toml`) and Windows uses `--platform win32`.
No new type errors; full hints. Fixing an error: resync affected baseline in same PR:

```bash
uv run mypy src/freeproxy --no-color-output > /tmp/mypy.out || true
uv run mypy-baseline sync --baseline-path mypy-baseline.txt < /tmp/mypy.out
uv run mypy src/freeproxy --platform win32 --no-color-output > /tmp/mypy-win32.out || true
uv run mypy-baseline sync --baseline-path mypy-baseline-win32.txt < /tmp/mypy-win32.out
```

`sync` rewrites whole baseline from current output; only for normal type errors (not fatal startup failure); review
diff (only fixed errors removed). Fatal mypy crash (exit > 1) reported separately in CI. Default format strips line
numbers (`file.py:0`): code moves don't resync; no `--preserve-position`. After `mypy`/plugin upgrade: resync in
that dependency PR, note new counts. Run `sync` with the matching command: no `--platform` flag for
`mypy-baseline.txt`, `--platform win32` for `mypy-baseline-win32.txt`.

## Ground rules

- One logical change per PR; no refactor/format churn/unrelated fixes.
- Bug fix: failing test first, smallest fix.
- Update `README.md` + `docs/*.md` on behavior/env/endpoints/limits changes.
- Keep OpenAI contract: request/response shapes, SSE, `tool_calls`, `reasoning_content`, usage.
- Dependencies via `uv add`/`uv remove`; commit `uv.lock`.

## Secrets

Never commit/log:

- `.env`, `config/providers.local.json`;
- `secrets/`, `tokens.sqlite`, cookies, captured auth files;
- API keys, upstream tokens, prompts, request bodies.

Dummy values in tests/fixtures; redact bug-report logs. Vulnerabilities: [SECURITY.md](SECURITY.md), not public issue.

## Streaming and rate-limit invariants

- Stream slots/semaphores/upstream responses released on completion, client disconnect, errors; reference: `ProxyStreamingResponse`.
- Client limits count one client request once; provider limits count each alias attempt once ([docs/rate-limiting.md](docs/rate-limiting.md)).
- Never forward client `Authorization`/`X-API-Key` upstream; only whitelisted provider headers.

## Tests

- `httpx.MockTransport`/fake native transports; never real upstreams/accounts.
- Cover routing, auth, rate limits, streaming, errors, not just happy path.
- No Playwright browser tests in default unit suite (CI may lack browser).

## Adding a provider or model

1. Add to `config/providers.json` with safe defaults, `${ENV_VAR}` secrets.
2. Focused routing/model-listing/error-mapping tests via mock transport.
3. Update `README.md`, `docs/providers.md` (+ `docs/api.md` if public surface changes).
4. Keep OpenAI-compatible request/response/SSE shapes.

## Project map

```text
src/freeproxy/
├── main.py, config.py, middleware.py, metrics.py  # app, settings, headers, metrics
├── rate_limit.py                                  # sliding window, daily quota, client limiter
├── providers/, native/, services/                 # HTTP/native providers, routing, streaming, admin ops
├── verification/, auth/                           # HITL captcha/WAF/auth broker, Playwright capture, token store
├── ui/, templates/ui/, static/ui/                 # /ui router, session/CSRF/CSP, Jinja2 pages, local assets
└── api/                                           # chat, models, health, admin
tests/                 # pytest + mock upstream transport
scripts/               # smoke, check_upstreams, run_upstreams, check_docs_links, check_docs_structure, check_env_docs, check_docs_budget
config/                # provider registry
examples/opencode.jsonc  # ready-to-use provider for OpenCode V2
examples/opencode.demo.jsonc  # keyless demo config (Pollinations)
examples/opencode-multi-agent.jsonc  # primary + subagents on different models
```

## Original projects

Grew from three web-chat proxies; protocols ported into `src/freeproxy/native/`. Originals:

| Provider | Original proxy | License |
|---|---|---|
| DeepSeek Web | [ForgetMeAI/FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI) | MIT |
| Qwen Chat | [y13sint/FreeQwenApi](https://github.com/y13sint/FreeQwenApi) | not specified |
| GLM / Z.AI | [izaart95-jpg/GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) | MIT |

One process for all providers; originals not needed alongside. GLM HTTP signature/SSE path from
[GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) (MIT); legacy captcha/device-token code not bundled:
no captcha solving/`captcha_verify_param`; native GLM fails closed. MIT text/copyright:
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## GitHub Wiki

`docs/` auto-published to [GitHub Wiki](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/wiki) by
[`.github/workflows/wiki.yml`](.github/workflows/wiki.yml) on `master` pushes (`workflow_dispatch` too).
`docs/*.md` is source of truth; edit `docs/`, not wiki. `Home.md`/`_Sidebar.md` generated; doc links → wiki
links, repo files → absolute GitHub URLs. Removed `docs/` pages removed; manual pages stay. Enable
**Settings → Actions → General → Workflow permissions → Read and write permissions** once, else `GITHUB_TOKEN`
can't push. First wiki page via web UI (exists).

Local check:

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.wiki.git /tmp/wiki
python scripts/sync_wiki.py --source docs --dest /tmp/wiki \
  --repo-url https://github.com/WorldOfPets/freeProxyOpenAiCompatibility
```

## ECC (skills / agents / plugins)

Approach/materials: [affaan-m/ECC](https://github.com/affaan-m/ecc) (MIT). `.opencode/skills/`: 6 adapted skills
(`fastapi-patterns`, `python-patterns`, `api-design`, `security-review`, `error-handling`, `verification-loop`).
`.opencode/agents/`: `fastapi-reviewer`, `python-reviewer`, `security-reviewer` (restricted permissions: read-only
verification, secret-path denies). Project agent rules: `AGENTS.md`. Full ECC OpenCode plugin not vendored
(Node/TypeScript runtime, unneeded Python hooks); install upstream, don't duplicate skills. Attribution/license:
[.opencode/README.md](.opencode/README.md), `.opencode/ECC-LICENSE`.

## Pull request checklist

- [ ] Small diff, one change.
- [ ] Tests added/updated, passing.
- [ ] `ruff check`, `ruff format --check` pass.
- [ ] `pytest -q` passes (+ coverage gate if affected).
- [ ] No secrets/tokens/unredacted logs.
- [ ] Streaming/rate-limit cleanup considered.
- [ ] Docs updated (behavior/env/endpoints/limits).
- [ ] User-visible change: [CHANGELOG](CHANGELOG.md) `[Unreleased]` entry.
- [ ] No unrelated formatting/refactors.

## Releases

Version location, CHANGELOG, portable snapshot. Before release: update [agent support matrix](docs/agents.md#чек-лист-перед-релизом), check [portable build](docs/portable.md#ci-и-релизы).

### Version source

Canonical: `project.version` in `pyproject.toml`. Update together:

1. `pyproject.toml`: `[project].version` (`packaging/build_portable.py` archive names);
2. `src/freeproxy/__init__.py`: `__version__` (CLI `--version`, demo, init, vault metadata);
3. `src/freeproxy/config.py`: `Settings.version` (`/health`, `/admin/status`, UI payloads);
4. `uv.lock`: `freeproxyapi` version (after `pyproject.toml` run `uv lock`, commit lockfile);
5. Desktop: `src-tauri/{Cargo.toml,Cargo.lock,tauri.conf.json,package.json,package-lock.json}`.
   `python3 packaging/check_release_version.py --tag vX.Y.Z` checks the release tag too.

`tests/test_release_metadata.py` fails on version drift or `description`/`keywords` not listing supported providers.

### Versioning

SemVer `MAJOR.MINOR.PATCH`: `MAJOR` incompatible API/behavior; `MINOR` feature/provider without breaks; `PATCH` fixes/docs/internal. Pre-`1.0.0` `MINOR` may break but CHANGELOG must say so. Tags `vX.Y.Z` (e.g. `v0.1.0`).

### CHANGELOG

[CHANGELOG.md](CHANGELOG.md): Keep a Changelog. User-facing PR adds `[Unreleased]` entry; release moves to `[X.Y.Z] - YYYY-MM-DD`. Internal refactors without visible effect may be omitted.

### Release checklist

1. `master` green in CI.
2. Update all version sources listed above; run `uv lock` and update desktop lockfiles.
3. Move `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD`; add comparison links (first release: after tag publish).
4. [Agent matrix checklist](docs/agents.md#чек-лист-перед-релизом): CLI versions, `auto`/`manual`/`incompatible`
   modes, owner, verification date.
5. Docs examples not pin old version (`/health`, OpenAPI, installation).
6. `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`,
   `uv run python scripts/check_docs_links.py`, `uv run python scripts/check_docs_structure.py`,
   `uv run python scripts/check_env_docs.py`, `uv run python scripts/check_docs_budget.py`, `uv run pytest -q`.
7. Commit `release: vX.Y.Z` with `uv.lock`, tag `vX.Y.Z`, push tag.
8. `.github/workflows/release.yml`: core/browser archives, core smoke, desktop builds,
   NSIS install/start/uninstall smoke on the exact release installer, `SHA256SUMS`,
   CycloneDX SBOM, GitHub Release. The NSIS smoke script is for disposable Windows CI runners only.
9. Verify assets/`SHA256SUMS`; open new `[Unreleased]` for next cycle.

### Desktop artifacts and manual smoke

`release.yml` publishes unsigned Linux AppImage and Windows NSIS (`*-setup.exe`, per-user `%LOCALAPPDATA%\FreeProxyAPI`,
data `%LOCALAPPDATA%\FreeProxyAPI\data`; uninstall keeps data unless "Delete app data" / `/S /DELETEAPPDATA`) with
`SHA256SUMS` and attestations. CI `desktop-nsis` covers silent install/smoke, uninstall (keep/delete data), ACL SIDs;
`desktop-window` covers the xvfb window.

Manual clean-machine smoke: install (including a machine without WebView2), sign in with captcha by hand, send a chat
message, launch OpenCode in a terminal, test the interactive uninstall checkbox, update over an existing install, and
confirm data is kept or deleted as chosen.

### Portable snapshot

Portable snapshot: core/browser archives, `SHA256SUMS`, SBOM in GitHub Release; built only by tag (`vX.Y.Z`) via
`release.yml` (regular CI archives = smoke artifacts). Rebuild for new tag when
code/dependencies/bundled assets/version/packaging change; docs-only changes outside archive need none. Never
overwrite release assets: fix ships as new `PATCH` tag + updated CHANGELOG/version.
