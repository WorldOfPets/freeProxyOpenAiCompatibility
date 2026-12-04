#!/bin/sh
# Shared first-run bootstrap for the FreeProxyAPI portable Linux archive.
#
# It installs a private Python virtual environment below $FP_HOME (or the
# per-user XDG data directory) and installs the wheel that ships in the same
# directory as this script.  Nothing is written outside the user's home and no
# sudo/root access is required.
set -eu

MODULE="${FREEPROXY_MODULE:-freeproxy.up}"
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

# Default data directory: $FP_HOME, else $XDG_DATA_HOME/freeproxy,
# else ~/.local/share/freeproxy.
if [ -z "${FP_HOME:-}" ]; then
    if [ -n "${XDG_DATA_HOME:-}" ]; then
        FP_HOME="$XDG_DATA_HOME/freeproxy"
    else
        FP_HOME="$HOME/.local/share/freeproxy"
    fi
fi
export FP_HOME

if ! mkdir -p "$FP_HOME"; then
    echo "FreeProxyAPI: cannot create $FP_HOME. Set FP_HOME to a writable directory." >&2
    exit 1
fi
# Keep tokens and browser profiles private.  The directory is empty until the
# first `freeproxy-auth login`; creating it now matches the documented layout.
mkdir -p "$FP_HOME/secrets"
chmod 700 "$FP_HOME/secrets" 2>/dev/null || true

# Seed the user configuration once, without overwriting later edits.
if [ "$ROOT" != "$FP_HOME" ]; then
    if [ ! -d "$FP_HOME/config" ] && [ -d "$ROOT/config" ]; then
        cp -R "$ROOT/config" "$FP_HOME/config"
    fi
fi
if [ ! -f "$FP_HOME/.env.example" ] && [ -f "$ROOT/.env.example" ]; then
    cp "$ROOT/.env.example" "$FP_HOME/.env.example"
fi

export FP_PROVIDERS_FILE="${FP_PROVIDERS_FILE:-$FP_HOME/config/providers.json}"
export FP_AUTH_STORE_PATH="${FP_AUTH_STORE_PATH:-$FP_HOME/secrets/tokens.json}"
export FP_AUTH_BROWSER_DIR="${FP_AUTH_BROWSER_DIR:-$FP_HOME/secrets/browser}"
if [ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ]; then
    if [ -d "$ROOT/ms-playwright" ]; then
        PLAYWRIGHT_BROWSERS_PATH="$ROOT/ms-playwright"
    else
        PLAYWRIGHT_BROWSERS_PATH="$FP_HOME/ms-playwright"
    fi
fi
export PLAYWRIGHT_BROWSERS_PATH

# Find uv: bundled, per-user install, then PATH.
UV=""
if [ -x "$ROOT/uv" ]; then
    UV="$ROOT/uv"
elif [ -x "$HOME/.local/bin/uv" ]; then
    UV="$HOME/.local/bin/uv"
elif command -v uv >/dev/null 2>&1; then
    UV=$(command -v uv)
fi
if [ -z "$UV" ]; then
    if ! command -v curl >/dev/null 2>&1; then
        echo "FreeProxyAPI: curl is required to download uv. Install curl or uv and retry." >&2
        exit 1
    fi
    echo "FreeProxyAPI: uv was not found; installing it to \$HOME/.local/bin ..." >&2
    curl -LsSf https://astral.sh/uv/install.sh | sh
    if [ -x "$HOME/.local/bin/uv" ]; then
        UV="$HOME/.local/bin/uv"
    else
        echo "FreeProxyAPI: could not obtain uv. Install it from https://docs.astral.sh/uv/ and retry." >&2
        exit 1
    fi
fi

VENV="$FP_HOME/venv"
PYTHON="$VENV/bin/python"
if [ ! -x "$PYTHON" ]; then
    echo "FreeProxyAPI: creating the portable Python environment ..." >&2
    "$UV" venv "$VENV" --python 3.12
fi

WHEEL=""
for candidate in "$ROOT"/freeproxyapi-*.whl; do
    if [ -f "$candidate" ]; then
        WHEEL="$candidate"
        break
    fi
done
if [ -z "$WHEEL" ]; then
    echo "FreeProxyAPI: the wheel is missing next to the launcher. Re-extract the archive." >&2
    exit 1
fi

STAMP="$VENV/.freeproxy-wheel"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$WHEEL" ]; then
    echo "FreeProxyAPI: installing the gateway (first run may take a few minutes) ..." >&2
    "$UV" pip install --python "$PYTHON" --reinstall "$WHEEL"
    printf '%s\n' "$WHEEL" >"$STAMP"
fi

if [ -n "${FREEPROXY_BROWSER:-}" ]; then
    echo "FreeProxyAPI: installing Chromium for Qwen into $PLAYWRIGHT_BROWSERS_PATH ..." >&2
    "$PYTHON" -m playwright install chromium
    echo "FreeProxyAPI: Chromium installed." >&2
    exit 0
fi

cd "$FP_HOME"
exec "$PYTHON" -m "$MODULE" "$@"
