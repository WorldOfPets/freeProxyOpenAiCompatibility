# Contributing to FreeProxyAPI

Thanks for taking the time to contribute. This project is a Python 3.12 /
FastAPI proxy that exposes one OpenAI-compatible API over the GLM, Qwen and
DeepSeek web chats. All three providers run natively inside the same process.

## Prerequisites

- Python **3.12+**
- [uv](https://docs.astral.sh/uv/)
- Google Chrome or Chromium **only** for manual Qwen auth
  (`uv run playwright install chromium`). The unit test suite does not need a
  browser and must not launch Playwright.

## Setup

```bash
uv sync
# Optional, only if you plan to run `freeproxy-auth login` for Qwen:
uv run playwright install chromium
```

Full install/run reference: [docs/installation.md](docs/installation.md).
Environment variables and `config/providers.json`:
[docs/configuration.md](docs/configuration.md).

## Checks before opening a PR

```bash
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_docs_links.py
uv run mypy src/freeproxy --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run mypy src/freeproxy --platform win32 --no-color-output | uv run mypy-baseline filter --baseline-path mypy-baseline-win32.txt
uv run pytest -q
uv run pytest -q --cov=freeproxy --cov-report=term-missing --cov-fail-under=85
```

CI runs the same commands.

## Type checking

`mypy` runs over `src/freeproxy` under two platform targets, both enforced by
the `Type check` CI job. The default Linux target (`platform = "linux"` in
`pyproject.toml`) uses `mypy-baseline.txt`; `--platform win32` checks the
Windows code paths and uses the separate `mypy-baseline-win32.txt`. Each file
is a `mypy-baseline` ratchet: locally and in CI run

```bash
uv run mypy src/freeproxy --no-color-output \
  | uv run mypy-baseline filter --baseline-path mypy-baseline.txt
uv run mypy src/freeproxy --platform win32 --no-color-output \
  | uv run mypy-baseline filter --baseline-path mypy-baseline-win32.txt
```

`filter` hides the errors and notes recorded in the committed baseline and
fails when new ones appear (`new:` count above zero). The Linux target typeshed
lacks Windows-only APIs (for example `msvcrt.locking`), while the win32
typeshed lacks POSIX-only APIs (for example `fcntl.flock`, `os.fchmod`), so
each target has its own baseline; keep each one resynced with its own platform
command. Do not add new type errors and keep full type hints in new code.

When you fix an error, resync the affected baseline in the same PR so it drops
the fixed entry:

```bash
uv run mypy src/freeproxy --no-color-output > /tmp/mypy.out || true
uv run mypy-baseline sync --baseline-path mypy-baseline.txt < /tmp/mypy.out
uv run mypy src/freeproxy --platform win32 --no-color-output > /tmp/mypy-win32.out || true
uv run mypy-baseline sync --baseline-path mypy-baseline-win32.txt < /tmp/mypy-win32.out
```

`sync` rewrites the whole baseline from the current output, so run it only when
mypy reports normal type errors (not a fatal startup failure) and review the
diff: it should only remove the errors you actually fixed in that platform
target. `filter` also fails while the baseline contains a resolved error
(`fixed:` count above zero): its
exit code is the number of new plus fixed entries, capped at 100. A fatal mypy
crash (exit code above 1, e.g. an unreadable file) is reported separately by the
CI job. The default baseline format strips
line numbers (`file.py:0`), so moving code does not force a resync; do not pass
`--preserve-position`. A `mypy` or plugin upgrade can change the error set:
resync the baseline in that dependency PR and note the new counts in the
description.

## Ground rules

- One logical change per PR. Do not mix refactors, formatting churn or
  unrelated fixes with behavior changes.
- Write a failing test first for bug fixes, then the smallest fix that makes
  it pass.
- Update `README.md` and the relevant `docs/*.md` when behavior, environment
  variables, endpoints or limits change.
- Keep the OpenAI contract intact: request/response shapes, SSE framing,
  `tool_calls`, `reasoning_content` and usage fields.
- Do not add dependencies casually; use `uv add` / `uv remove` and commit the
  updated `uv.lock`.

## Secrets

Never commit or log:

- `.env`, `config/providers.local.json`;
- `secrets/`, `tokens.sqlite`, cookies, captured auth files;
- API keys, upstream tokens, prompts or request bodies.

Use dummy values in tests and fixtures. When reporting a bug, redact logs.
For vulnerabilities, follow [SECURITY.md](SECURITY.md) instead of opening a
public issue.

## Tests

- Use `httpx.MockTransport` or fake native transports; tests must never call
  real upstreams or real accounts.
- Cover routing, auth, rate limits, streaming and error paths, not just the
  happy path.
- Do not run Playwright browser tests in the default unit suite (CI may not
  have a browser).

## Project map

```text
src/freeproxy/
├── main.py              # create_app, lifespan, exception handlers
├── config.py            # pydantic-settings + providers.json
├── rate_limit.py        # sliding window, daily quota, client limiter
├── middleware.py        # request id, security headers, access log
├── metrics.py
├── providers/           # HTTP-адаптер и runtime провайдера
├── native/              # GLM/Qwen/DeepSeek/GigaChat in-process providers
├── verification/        # HITL captcha/WAF/auth broker, CLI and profile handoff
├── services/            # routing + proxy/streaming + shared admin operations
├── auth/                # Playwright capture, token store, encrypted profile export/import
├── ui/                  # /ui router, session/CSRF/CSP, payloads, SSE test chat
├── templates/ui/        # Jinja2 pages (русский интерфейс)
├── static/ui/           # локальные app.css/app.js без CDN
└── api/                 # chat, models, health, admin
tests/                   # pytest + mock upstream transport
scripts/                 # smoke, check_upstreams, run_upstreams, check_docs_links
config/                  # реестр провайдеров
examples/opencode.jsonc  # готовый provider для OpenCode V2
examples/opencode.demo.jsonc  # демо-конфиг без ключа (Pollinations)
examples/opencode-multi-agent.jsonc  # primary + субагенты на разных моделях
```

## Streaming and rate-limit invariants

- Any slot, semaphore or upstream response acquired for a stream must be
  released on normal completion, client disconnect and errors.
  `ProxyStreamingResponse` is the reference pattern.
- One client request is counted once by client limits; every alias attempt is
  counted once by provider limits. See [docs/rate-limiting.md](docs/rate-limiting.md).
- Never forward the client's `Authorization` / `X-API-Key` upstream; only the
  whitelisted provider headers are allowed.

## Adding a provider or model

1. Add the provider or model to `config/providers.json` with safe defaults and
   `${ENV_VAR}` placeholders for secrets.
2. Add focused tests for routing, model listing and error mapping using a mock
   transport.
3. Update `README.md` and `docs/providers.md` (plus `docs/api.md` when the
   public surface changes).
4. Keep the OpenAI-compatible request/response and SSE shapes unchanged.

## Original projects

FreeProxyAPI grew from three proxy servers for web chats. Their protocols were
ported into `src/freeproxy/native/`, but the original projects remain a useful
reference and are updated when the web APIs change:

| Provider | Original proxy | License |
|---|---|---|
| DeepSeek Web | [ForgetMeAI/FreeDeepseekAPI](https://github.com/ForgetMeAI/FreeDeepseekAPI) | MIT |
| Qwen Chat | [y13sint/FreeQwenApi](https://github.com/y13sint/FreeQwenApi) | not specified |
| GLM / Z.AI | [izaart95-jpg/GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) | MIT |

They no longer need to run alongside FreeProxyAPI: all providers work inside one
process. The GLM HTTP signature/SSE path was ported from
[GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API) (MIT). Its legacy
captcha/device-token code is no longer bundled: FreeProxyAPI does not solve
captcha or mint `captcha_verify_param`, and native GLM fails closed. The MIT
license text and copyright are preserved in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## GitHub Wiki

Docs from `docs/` are published automatically to the
[GitHub Wiki](https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/wiki)
by [`.github/workflows/wiki.yml`](.github/workflows/wiki.yml) on pushes to
`master` (and manually via `workflow_dispatch`).

- `docs/*.md` is the source of truth; wiki pages are generated and must not be
  edited by hand.
- `Home.md` and `_Sidebar.md` are generated automatically.
- Links between docs become wiki links; links to repository files become
  absolute GitHub URLs.
- Pages removed from `docs/` are removed from the wiki; manually created pages
  are left alone.
- Enable **Settings → Actions → General → Workflow permissions → Read and write
  permissions** once, otherwise `GITHUB_TOKEN` cannot push the wiki. The first
  wiki page must be created through the web UI (it already exists).

Local check:

```bash
git clone https://github.com/WorldOfPets/freeProxyOpenAiCompatibility.wiki.git /tmp/wiki
python scripts/sync_wiki.py --source docs --dest /tmp/wiki \
  --repo-url https://github.com/WorldOfPets/freeProxyOpenAiCompatibility
```

## ECC (skills / agents / plugins)

The project uses the approach and materials from
[affaan-m/ECC](https://github.com/affaan-m/ecc) (MIT):

- `.opencode/skills/` contains adapted ECC skills: `fastapi-patterns`,
  `python-patterns`, `api-design`, `security-review`, `error-handling`,
  `verification-loop`.
- `.opencode/agents/` contains read-only ECC subagents: `fastapi-reviewer`,
  `python-reviewer`, `security-reviewer`. Their frontmatter is converted to
  OpenCode V2, the model is inherited from the parent, and edit/shell access is
  restricted.
- `AGENTS.md` contains the project rules for agents.
- The full ECC OpenCode plugin is not vendored: it pulls a Node/TypeScript
  runtime and hooks that the Python service does not need. If you need full
  ECC, install it from the upstream repository and do not duplicate the skills.

Attribution and license: [.opencode/README.md](.opencode/README.md),
`.opencode/ECC-LICENSE`.

## Pull request checklist

- [ ] Diff is small and scoped to one change.
- [ ] Tests added or updated and passing.
- [ ] `ruff check` and `ruff format --check` pass.
- [ ] `pytest -q` passes (and coverage gate, if affected).
- [ ] No secrets, tokens or unredacted logs in the diff.
- [ ] Streaming and rate-limit cleanup considered.
- [ ] Docs updated when behavior, env vars, endpoints or limits changed.
- [ ] User-visible changes have a [CHANGELOG](CHANGELOG.md) entry under `[Unreleased]`.
- [ ] No unrelated formatting or refactors.
