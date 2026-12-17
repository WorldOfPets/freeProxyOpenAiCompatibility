# Security Policy

## Reporting a vulnerability

Please **do not open a public issue** for security vulnerabilities.

Use GitHub private vulnerability reporting:

<https://github.com/WorldOfPets/freeProxyOpenAiCompatibility/security/advisories/new>

Include a description, affected version/commit, reproduction steps and impact.
Never include real API keys, upstream tokens, cookies, `.env` contents or
captured auth files. Redact logs before attaching them.

## If a token leaked

1. Revoke the leaked credential and log in again:
   `uv run freeproxy-auth login <provider>` (or `login all` for DeepSeek, Qwen
   and GLM), then confirm with `uv run freeproxy-auth status`.
2. Rotate client keys in `FP_API_KEYS` and restart the proxy.
3. Check access logs and `/admin/*` state for unexpected usage.
4. If the leak came from this repository, report it through the private
   advisory link above.

## Captured session data

If captured account, device or session data was committed to this repository:

1. Revoke/rotate the upstream session or token with the provider first.
2. Replace the data in the current tree with deterministic synthetic
   placeholders; never commit a real capture, even in tests or fixtures.
3. Do not silently rewrite shared Git history. A history rewrite requires
   maintainer coordination, a rotation check and a coordinated force-push.
   Until that happens, assume historical commits still contain the data.

Removing the current file does not erase prior commits. Treat the captured
session as compromised regardless of the current tree state.

## Merging a capture-cleanup pull request

A pull request that removes captured session data must stay in draft until the
PR records both of these decisions:

1. The account owner confirms that the exposed session/token was revoked or
   rotated. Do not paste the old or new secret values into the PR.
2. A maintainer explicitly accepts the history decision: either coordinate a
   force-push after rotation, or accept that old public commits still contain
   the data. A cleanup commit alone is not a history rewrite.

Reviewers should treat a missing confirmation as a blocking security gate, not
as a documentation nit.

## Deployment and safe operation

- This is an unofficial tool. Using web chats through a proxy may violate
  provider ToS and accounts may be restricted. It is intended for local
  experiments, not production.
- Upstreams must be authorized manually; the gateway does not open a browser and
  never bypasses captcha. Automatic captcha solving is not supported, including
  GLM: the gateway does not mint `captcha_verify_param`, so native GLM fails
  closed. For expired sessions, use `freeproxy-verify`; it opens the profile
  only after your confirmation.
- GLM, Qwen, DeepSeek and GigaChat may change internal APIs, limits and model
  names. When something breaks, check the upstream first, then run
  `scripts/check_upstreams.py`.
- GigaChat is an official paid API: it needs `GIGA_*` credentials and the
  Russian CA bundle; quotas and billing are controlled by the GigaChat account.
- Do not expose upstream ports to the internet. Keep them on loopback.
- Always set `FP_API_KEYS` when the gateway is reachable beyond localhost.
  `FP_ALLOW_ANONYMOUS` works only when the key list is empty.
- Behind a reverse proxy, set `FP_ADMIN_API_KEY`: without it `/ui` and
  `/admin/*` stay closed. Only an explicit `FP_LOCAL_UI=1` opens them, and then
  only for a direct loopback request with a loopback `Host`; requests with
  `X-Forwarded-For` are blocked, and POST additionally requires
  `X-FreeProxy-Admin: true` (CSRF protection).
- `uv run freeproxy-up` prepares a keyless loopback UI by default: it clears
  `FP_ADMIN_API_KEY` in `.env` (with a backup for an existing file), writes
  `FP_LOCAL_UI=1`, starts the gateway and opens `http://127.0.0.1:8080/ui` in
  the browser (if the browser does not open, open the URL manually). The UI and
  `/admin/*` then work only from loopback and reject forwarding headers. This is
  intended for a single trusted loopback machine only: a same-host reverse proxy
  is not detected and can rewrite `Host` to loopback and hide the real peer, so
  any shared or proxied host must keep `FP_ADMIN_API_KEY` (`FP_LOCAL_UI=false`)
  and be started directly with `uv run freeproxy` rather than `freeproxy-up`.
  The command refuses when `FP_ADMIN_API_KEY` is set in the process environment,
  or when `FP_LOCAL_UI` is explicitly false/0/no/off there; it also refuses
  without `--force` when `FP_HOST` (in `.env` or the process environment) or the
  `--base-url` host is not loopback, or `FP_TRUST_PROXY_HEADERS=true`. `--force`
  bypasses only the non-loopback/trusted-proxy warning, never the process-
  environment refusals. Restart the gateway to apply `.env` changes.
- For a TLS proxy in front of `/ui`, set `FP_ADMIN_API_KEY` and, if the proxy is
  not a loopback peer, `FP_TRUST_PROXY_HEADERS=true`. Enable the flag only when
  the proxy removes client `X-Forwarded-Proto`/`X-Forwarded-For`/`X-Real-IP`;
  otherwise scheme/Origin and throttling can be spoofed.
- Never log `.env`, `secrets/tokens.json`, `deepseek-auth.json`, `session/`
  or browser profiles. `secrets/` is excluded through
  `.gitignore`.
- `X-Forwarded-For` is not used to identify API clients: `freeproxy` and the
  Docker image run uvicorn with `--no-proxy-headers`. Behind a reverse proxy,
  anonymous mode treats all clients as one; use API keys. If you run uvicorn
  manually and trust the proxy, enable proxy headers explicitly and restrict
  `--forwarded-allow-ips`. For UI/admin throttling and `X-Forwarded-Proto`
  there is a separate `FP_TRUST_PROXY_HEADERS` opt-in (only with an admin key
  and a trusted proxy).

See [docs/configuration.md](docs/configuration.md) for environment variables,
[docs/installation.md](docs/installation.md) for setup, and
[docs/troubleshooting.md](docs/troubleshooting.md) for diagnostics.

## Supported versions

Security fixes are applied to the latest `master` and the current `0.1.x`
release line. Older commits are not supported.
