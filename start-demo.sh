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
export FP_DEMO_WRAPPED=1

if command -v uv >/dev/null 2>&1; then
    if uv run freeproxy-demo; then status=0; else status=$?; fi
elif command -v python3 >/dev/null 2>&1; then
    if python3 -m freeproxy.demo; then status=0; else status=$?; fi
else
    echo "Neither uv nor python3 was found. Install uv: https://docs.astral.sh/uv/" >&2
    exit 1
fi

if [ "$status" -eq 0 ]; then
    echo "Gateway stopped."
else
    echo "Demo gateway failed with exit code $status." >&2
fi
if ls opencode.jsonc.normal-backup-* >/dev/null 2>&1; then
    echo
    echo "To restore your normal OpenCode config, pick a backup by modification time:"
    echo "  ls -lt opencode.jsonc.normal-backup-*"
    echo "  cp <chosen-backup> opencode.jsonc"
fi
exit "$status"
