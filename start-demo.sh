#!/usr/bin/env sh
# Start FreeProxyAPI in demo mode from this repository directory.
# Works on Linux and macOS; Windows uses the .cmd launcher in the repo root.
#
# The launcher is intentionally demo-only: the gateway listens on loopback,
# allows anonymous clients, uses a five-requests/day demo quota, clears client
# keys and reaches only the demo provider. Explicit `FP_DEMO_PROVIDER=false`
# (or 0/no/off) in .env is never overridden: the launcher refuses to start.
# Never send secrets or personal data: prompts go to a public third-party service.
set -eu

cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
    exec uv run freeproxy-demo
fi

if command -v python3 >/dev/null 2>&1; then
    exec python3 -m freeproxy.demo
fi

echo "Neither uv nor python3 was found. Install uv: https://docs.astral.sh/uv/" >&2
exit 1
