# ECC-derived skills and agents

This directory contains a curated, adapted subset of
[affaan-m/ECC](https://github.com/affaan-m/ecc), pinned at commit
`4adeee6732a12d1540f49a4d50a38ce8c97f9a53` (MIT).

ECC is an agent harness operating system with planning, review, security,
testing and verification workflows. This repository uses the parts that fit a
Python/FastAPI service without vendoring ECC's Node/TypeScript runtime.

## Skills

Copied from ECC `skills/` and auto-discovered by OpenCode:

Core service work:

- `fastapi-patterns` — app structure, dependencies, async handlers, Pydantic v2.
- `python-patterns` — typing, exceptions, context managers, idioms.
- `api-design` — status codes, errors, rate-limit headers, versioning.
- `security-review` — secrets, auth, input validation, OWASP checks.
- `error-handling` — typed errors, retries, circuit breakers.
- `verification-loop` — build/lint/test/security/diff verification.

Testing:

- `python-testing` — pytest fixtures, mocking, parametrization, coverage.
- `tdd-workflow` — red/green/refactor with behavioural test coverage.
- `e2e-testing` — Playwright Page Object Model, artifacts, flaky-test triage.

Operations and release:

- `docker-patterns` — Dockerfile/Compose hardening, volumes, networking.
- `deployment-patterns` — CI/CD, health checks, rollback, production readiness.
- `production-audit` — local-evidence pre-launch and post-merge audit.
- `web-perimeter-owasp-2025-audit` — passive edge/perimeter checks (OWASP 2025).

Engineering hygiene:

- `coding-standards` — naming, readability, immutability, review baseline.
- `git-workflow` — branching, commit conventions, history cleanup, conflicts.
- `github-ops` — issue/PR/CI/release operations with `gh`.
- `conventional-commit-review` — drafts a Conventional Commits message.

Design and contracts:

- `contract-first` — OpenAPI/JSON Schema as the single source of truth.
- `architecture-decision-records` — numbered ADRs in `docs/adr/`.
- `latency-critical-systems` — p50/p95/p99, freshness, queue depth, hot paths.

## Agents

Adapted from ECC `agents/`:

- `fastapi-reviewer` — async correctness, DI, OpenAPI, production readiness.
- `python-reviewer` — Pythonic code, typing, security, performance.
- `security-reviewer` — auth, headers, secrets, SSRF, rate-limit bypasses.
- `code-reviewer` — general correctness/security/maintainability review.
- `silent-failure-hunter` — swallowed errors, bad fallbacks, cleanup leaks.
- `pr-test-analyzer` — behavioural test coverage of a pull request.
- `performance-optimizer` — event loop, httpx reuse, streaming, memory.
- `code-simplifier` — behaviour-preserving simplification proposals.
- `type-design-analyzer` — Pydantic/type invariants and encapsulation.
- `tdd-guide` — tests-first workflow and coverage.
- `planner` — ordered implementation plans with risks.
- `architect` — design review against the documented request flow.

Changes from the ECC originals:

- removed ECC's `model:` field (OpenCode inherits the parent model);
- removed the V1 `tools:` field and added OpenCode V2 `mode`/`permissions`;
- edit access denied for every subagent; shell limited to read-only `git`
  commands plus `uv run pytest*` / `uv run ruff*` (the performance agent may
  also run `scripts/check_upstreams.py`);
- added a short project-context section;
- removed guidance that does not apply to this service (Node/React tooling).

Use them from OpenCode, for example:

```text
Use the fastapi-reviewer subagent to review the current changes.
Use the security-reviewer subagent to audit src/freeproxy.
Use the silent-failure-hunter subagent on the streaming cleanup paths.
```

## License

ECC is MIT-licensed. The original license is reproduced in
`ECC-LICENSE`. Upstream skills and agent prompts remain copyright their
authors; modifications are limited to the frontmatter and project notes
described above.

## Full ECC plugin (optional)

The full ECC OpenCode plugin adds hooks, custom tools and session automation.
It is **not** bundled here because it requires a Node/TypeScript runtime and is
not needed to run this Python service. If you want it, install `ecc-universal`
from its official npm package and follow ECC's `.opencode/README.md` for the
current OpenCode plugin syntax. Do not stack a manual ECC install on top of the
plugin. Official sources: <https://github.com/affaan-m/ECC>,
<https://ecc.tools>.
