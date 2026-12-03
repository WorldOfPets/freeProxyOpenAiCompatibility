#!/usr/bin/env sh
# Start FreeProxyAPI in demo mode from this repository directory.
# Works on Linux and macOS; Windows uses the .cmd launcher in the repo root.
#
# This launcher is intentionally demo-only: it listens on loopback, allows
# anonymous clients and uses a separate five-requests/day demo quota. Explicit
# values in the process environment or in .env are never overridden.
# Never send secrets or personal data: prompts go to a public third-party service.
set -eu

cd "$(dirname "$0")"

env_has() {
    [ -f .env ] && grep -Eq "^[[:space:]]*$1[[:space:]]*=" .env
}

set_demo_default() {
    name=$1
    value=$2
    eval "already=\${$name+x}"
    if [ -n "$already" ] || env_has "$name"; then
        return
    fi
    eval "export $name=\$value"
}

# The demo must never be reachable from the network.
FP_HOST=127.0.0.1
export FP_HOST

set_demo_default FP_DEMO_PROVIDER true

case "${FP_DEMO_PROVIDER:-}" in
    true | TRUE | True | 1 | yes | YES | Yes | on | ON | On)
        set_demo_default FP_ALLOW_ANONYMOUS true
        set_demo_default FP_ANONYMOUS_DAILY_REQUESTS 5
        ;;
esac

if command -v uv >/dev/null 2>&1; then
    exec uv run freeproxy
fi

if command -v python3 >/dev/null 2>&1; then
    exec python3 -m freeproxy
fi

echo "Neither uv nor python3 was found. Install uv: https://docs.astral.sh/uv/" >&2
exit 1
