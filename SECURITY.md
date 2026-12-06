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
   `uv run freeproxy-auth login <provider>` (or `login all`), then confirm with
   `uv run freeproxy-auth status`.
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

## Supported versions

Security fixes are applied to the latest `master` and the current `0.1.x`
release line. Older commits are not supported.
