# Contributing to FreeProxyAPI

FreeProxyAPI is a Python 3.12 / FastAPI proxy that exposes one OpenAI-compatible
API over the GLM, Qwen and DeepSeek web chats; all three run natively in the
same process.

## Prerequisites

- Python **3.12+** and [uv](https://docs.astral.sh/uv/).
- Google Chrome or Chromium for browser auth; otherwise run `uv run playwright install chromium`. The unit test suite does not need a browser and must not launch Playwright.

## Setup

```bash
uv sync
uv run playwright install chromium  # optional if Google Chrome is not available
```

Full install/run reference: [docs/installation.md](docs/installation.md). Environment variables and `config/providers.json`: [docs/configuration.md](docs/configuration.md).

## Checks before opening a PR

```bash
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_docs_links.py
uv run mypy src/freeproxy --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run pytest -q
uv run pytest -q --cov=freeproxy --cov-report=term-missing --cov-fail-under=85
```

CI runs the same commands.

## Type checking

`mypy` runs over `src/freeproxy` in a Linux-only `Type check` CI job. Known
errors are frozen in `mypy-baseline.txt`; `mypy-baseline` is a ratchet. Run:

```bash
uv run mypy src/freeproxy --no-color-output \
  | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
```

`filter` hides recorded errors and fails when new ones appear (`new:` above zero). Do not add new type errors; keep full type hints. When you fix an error, resync the baseline in the same PR:

```bash
uv run mypy src/freeproxy --no-color-output > /tmp/mypy.out || true
uv run mypy-baseline sync --baseline-path mypy-baseline.txt < /tmp/mypy.out
```

`sync` rewrites the whole baseline from current output; run it only on normal type errors (not a fatal startup failure) and review the diff: it should only remove fixed errors. `filter` also fails while resolved entries remain (`fixed:` above zero); exit code is new plus fixed entries, capped at 100. A fatal mypy crash (exit > 1) is reported separately by CI. The default format strips line numbers (`file.py:0`), so moving code does not force a resync; do not pass `--preserve-position`. After a `mypy`/plugin upgrade, resync the baseline in that dependency PR and note the new counts.

## Ground rules

- One logical change per PR. Do not mix refactors, formatting churn or unrelated fixes with behavior changes.
- For bug fixes, write a failing test first, then the smallest fix that makes it pass.
- Update `README.md` and the relevant `docs/*.md` when behavior, environment variables, endpoints or limits change.
- Keep the OpenAI contract intact: request/response shapes, SSE framing, `tool_calls`, `reasoning_content` and usage fields.
- Do not add dependencies casually; use `uv add` / `uv remove` and commit the updated `uv.lock`.

## Secrets

Never commit or log:

- `.env`, `config/providers.local.json`;
- `secrets/`, `tokens.sqlite`, cookies, captured auth files;
- API keys, upstream tokens, prompts or request bodies.

Use dummy values in tests and fixtures. Redact logs in bug reports. For
vulnerabilities, follow [SECURITY.md](SECURITY.md) instead of opening a public
issue.

## Streaming and rate-limit invariants

- Any slot, semaphore or upstream response acquired for a stream must be released on normal completion, client disconnect and errors. `ProxyStreamingResponse` is the reference pattern.
- One client request is counted once by client limits; every alias attempt is counted once by provider limits. See [docs/rate-limiting.md](docs/rate-limiting.md).
- Never forward the client's `Authorization` / `X-API-Key` upstream; only the whitelisted provider headers are allowed.

## Tests

- Use `httpx.MockTransport` or fake native transports; tests must never call real upstreams or real accounts.
- Cover routing, auth, rate limits, streaming and error paths, not just the happy path.
- Do not run Playwright browser tests in the default unit suite (CI may not have a browser).

## Adding a provider or model

1. Add the provider or model to `config/providers.json` with safe defaults and
   `${ENV_VAR}` placeholders for secrets.
2. Add focused tests for routing, model listing and error mapping using a mock
   transport.
3. Update `README.md` and `docs/providers.md` (plus `docs/api.md` when the
   public surface changes).
4. Keep the OpenAI-compatible request/response and SSE shapes unchanged.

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
scripts/               # smoke, check_upstreams, run_upstreams, check_docs_links
config/                # provider registry
examples/opencode.jsonc  # ready-to-use provider for OpenCode V2
examples/opencode.demo.jsonc  # keyless demo config (Pollinations)
examples/opencode-multi-agent.jsonc  # primary + subagents on different models
```

## Original projects

FreeProxyAPI grew from three proxy servers for web chats; their protocols were ported into `src/freeproxy/native/`. The originals remain a reference:

| Provider | Original proxy | License |
|---|---|---|
| DeepSeek Web | [ForgetMeAI/FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI) | MIT |
| Qwen Chat | [y13sint/FreeQwenApi](https://github.com/y13sint/FreeQwenApi) | not specified |
| GLM / Z.AI | [izaart95-jpg/GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) | MIT |

You no longer need to run them alongside FreeProxyAPI: all providers work in one process. The GLM HTTP signature/SSE path was ported from [GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) (MIT). Its legacy captcha/device-token code is not bundled: FreeProxyAPI does not solve captcha or mint `captcha_verify_param`, and native GLM fails closed. The MIT license text and copyright are in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## GitHub Wiki

Docs from `docs/` are published automatically to the [GitHub Wiki](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/wiki) by [`.github/workflows/wiki.yml`](.github/workflows/wiki.yml) on pushes to `master` (or `workflow_dispatch`). `docs/*.md` is the source of truth; edit `docs/`, not the wiki. `Home.md` and `_Sidebar.md` are generated; links between docs become wiki links and repo file links become absolute GitHub URLs. Removed `docs/` pages are removed from the wiki; manually created pages are left alone. Enable **Settings → Actions → General → Workflow permissions → Read and write permissions** once, otherwise `GITHUB_TOKEN` cannot push. The first wiki page must be created via the web UI (it already exists).

Local check:

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.wiki.git /tmp/wiki
python scripts/sync_wiki.py --source docs --dest /tmp/wiki \
  --repo-url https://github.com/WorldOfPets/freeProxyOpenAiCompatibility
```

## ECC (skills / agents / plugins)

The project uses the approach and materials from [affaan-m/ECC](https://github.com/affaan-m/ecc) (MIT). `.opencode/skills/` contains adapted ECC skills (9): `fastapi-patterns`, `python-patterns`, `api-design`, `error-handling`, `security-review`, `verification-loop`, `coding-standards`, `python-testing`, `tdd-workflow`. `.opencode/agents/` contains `lead`, `programmer`, `verifier`, `docs-writer` and `security-reviewer` with restricted permissions (read-only verification, secret-path denies). `AGENTS.md` contains the project rules for agents. The full ECC OpenCode plugin is not vendored: it pulls a Node/TypeScript runtime and hooks the Python service does not need; install it from upstream and do not duplicate the skills. Attribution and license: [.opencode/README.md](.opencode/README.md), `.opencode/ECC-LICENSE`.

## Pull request checklist

- [ ] Diff is small and scoped to one change.
- [ ] Tests added or updated and passing.
- [ ] `ruff check` and `ruff format --check` pass.
- [ ] `pytest -q` passes (and the coverage gate, if affected).
- [ ] No secrets, tokens or unredacted logs in the diff.
- [ ] Streaming and rate-limit cleanup considered.
- [ ] Docs updated when behavior, env vars, endpoints or limits changed.
- [ ] User-visible changes have a [CHANGELOG](CHANGELOG.md) entry under `[Unreleased]`.
- [ ] No unrelated formatting or refactors.

## Releases

This section covers where the version lives, how the CHANGELOG is maintained and
when the portable snapshot is rebuilt. Before a release, update the
[agent support matrix](docs/agents.md#чек-лист-перед-релизом) and check the
[portable build](docs/portable.md#ci-и-релизы).

### Version source

The canonical version is `project.version` in `pyproject.toml`. On release,
update these four places together:

1. `pyproject.toml` — `[project].version` (used by `packaging/build_portable.py`
   for archive names);
2. `src/freeproxy/__init__.py` — `__version__` (CLI `--version`, demo, init and
   vault metadata);
3. `src/freeproxy/config.py` — `Settings.version` (`/health`, `/admin/status`,
   UI payloads);
4. `uv.lock` — the `freeproxyapi` package version (after changing
   `pyproject.toml`: run `uv lock` and commit the lockfile).

`tests/test_release_metadata.py` fails when the version is out of sync or when
`description`/`keywords` in `pyproject.toml` do not list the supported
providers.

### Versioning

SemVer `MAJOR.MINOR.PATCH`:

- `MAJOR` — an incompatible change to the public API or behavior;
- `MINOR` — a new feature or provider without breaking changes;
- `PATCH` — fixes, documentation and internal changes.

Before `1.0.0`, breaking changes are allowed in `MINOR`, but they must be
explicitly described in the CHANGELOG. Release tags use `vX.Y.Z` (for example,
`v0.1.0`).

### CHANGELOG

[CHANGELOG.md](CHANGELOG.md) follows Keep a Changelog. Every user-facing PR adds
an entry under `[Unreleased]`; on release, entries move to
`[X.Y.Z] - YYYY-MM-DD`. Internal refactors without a user-visible effect may be
omitted.

### Release checklist

1. Make sure `master` is green in CI.
2. Update the version in the four places listed under "Version source"; after
   changing `pyproject.toml`, run `uv lock` and commit `uv.lock`.
3. Move `[Unreleased]` entries to `[X.Y.Z] - YYYY-MM-DD` and add version
   comparison links (for the first release — right after publishing the tag).
4. Go through the [agent matrix checklist](docs/agents.md#чек-лист-перед-релизом):
   CLI versions, `auto`/`manual`/`incompatible` modes, owner and verification
   date.
5. Check that documentation examples do not pin an old version (`/health`,
   OpenAPI, installation).
6. Run `uv lock --check`, `uv run ruff check .`,
   `uv run ruff format --check .`, `uv run python scripts/check_docs_links.py`
   and `uv run pytest -q`.
7. Commit `release: vX.Y.Z` together with `uv.lock`, tag it `vX.Y.Z` and push
   the tag.
8. Wait for `.github/workflows/release.yml`: it builds the core/browser archives,
   smoke-tests core, generates `SHA256SUMS` and the CycloneDX SBOM and publishes
   the GitHub Release.
9. Verify the release assets and `SHA256SUMS`; after publishing, open a new
   `[Unreleased]` section for the next cycle.

### Portable snapshot

The portable snapshot consists of the core/browser archives, `SHA256SUMS` and
the SBOM attached to the GitHub Release. It is built only from a release tag
(`vX.Y.Z`) by the `release.yml` workflow; archives from regular CI are smoke
artifacts, not a release snapshot.

The snapshot must be rebuilt for a new tag when changes affect code,
dependencies, bundled assets, version or packaging. Docs-only changes that are
not included in the archive do not require a new snapshot. Do not overwrite
assets of an existing release: to ship a fix, create a new `PATCH` tag with an
updated CHANGELOG and version.
