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

# OpenCode reads `opencode.jsonc` from the project root. Keep every config we
# replace under a numbered backup, so restoring/editing the normal config
# between demo runs can never be silently overwritten.
install_demo_config() {
    demo_config="examples/opencode.demo.jsonc"
    root_config="opencode.jsonc"

    if [ ! -f "$demo_config" ]; then
        echo "Demo OpenCode config not found: $demo_config" >&2
        return 1
    fi
    # An exact comparison avoids mistaking a user config that merely mentions
    # `freeproxy-demo` for the already-installed demo config.
    if [ -f "$root_config" ] && cmp -s "$demo_config" "$root_config"; then
        return 0
    fi

    if [ -f "$root_config" ]; then
        index=1
        while [ -e "opencode.jsonc.normal-backup-$index" ]; do
            index=$((index + 1))
        done
        backup_config="opencode.jsonc.normal-backup-$index"
        cp "$root_config" "$backup_config"
        echo "Backed up the current OpenCode config to $backup_config"
    fi
    cp "$demo_config" "$root_config"
    echo "Installed the demo OpenCode config as $root_config"
}

# The demo must never be reachable from the network.
FP_HOST=127.0.0.1
export FP_HOST

set_demo_default FP_DEMO_PROVIDER true

case "${FP_DEMO_PROVIDER:-}" in
    true | TRUE | True | 1 | yes | YES | Yes | on | ON | On)
        set_demo_default FP_ALLOW_ANONYMOUS true
        set_demo_default FP_ANONYMOUS_DAILY_REQUESTS 5
        install_demo_config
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
