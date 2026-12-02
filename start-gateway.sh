#!/usr/bin/env sh
# Start FreeProxyAPI from this repository directory.
# Works on Linux and macOS; Windows uses the .cmd launcher in the repo root.
set -eu

cd "$(dirname "$0")"

# Demo defaults: a fresh clone works without .env, an account or a client key.
# The demo launcher always listens on loopback. The anonymous quota is separate
# from FP_CLIENT_DAILY_REQUESTS, so clients with a key keep the normal quota.
# Never send secrets or personal data: prompts go to a public third-party service.
FP_HOST=127.0.0.1
: "${FP_ALLOW_ANONYMOUS:=true}"
: "${FP_DEMO_PROVIDER:=true}"
: "${FP_ANONYMOUS_DAILY_REQUESTS:=5}"
export FP_HOST FP_ALLOW_ANONYMOUS FP_DEMO_PROVIDER FP_ANONYMOUS_DAILY_REQUESTS

if command -v uv >/dev/null 2>&1; then
    exec uv run freeproxy
fi

if command -v python3 >/dev/null 2>&1; then
    exec python3 -m freeproxy
fi

echo "Neither uv nor python3 was found. Install uv: https://docs.astral.sh/uv/" >&2
exit 1
