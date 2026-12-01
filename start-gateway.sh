#!/usr/bin/env sh
# Start FreeProxyAPI from this repository directory.
# Works on Linux and macOS; Windows uses the .cmd launcher in the repo root.
set -eu

cd "$(dirname "$0")"

# Demo defaults: a fresh clone works without .env, an account or a client key.
# Set these variables yourself to override them.
: "${FP_ALLOW_ANONYMOUS:=true}"
: "${FP_DEMO_PROVIDER:=true}"
: "${FP_CLIENT_DAILY_REQUESTS:=5}"
export FP_ALLOW_ANONYMOUS FP_DEMO_PROVIDER FP_CLIENT_DAILY_REQUESTS

if command -v uv >/dev/null 2>&1; then
    exec uv run freeproxy
fi

if command -v python3 >/dev/null 2>&1; then
    exec python3 -m freeproxy
fi

echo "Neither uv nor python3 was found. Install uv: https://docs.astral.sh/uv/" >&2
exit 1
