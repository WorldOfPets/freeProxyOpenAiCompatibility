#!/bin/sh
# Shared first-run bootstrap for the FreeProxyAPI portable Linux archive.
#
# It installs a private Python virtual environment below $FP_HOME (or the
# per-user XDG data directory) and installs the wheel that ships in the same
# directory as this script.  Nothing is written outside the user's home and no
# sudo/root access is required.
set -eu
umask 077

MODULE="${FREEPROXY_MODULE:-freeproxy.up}"
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

# Default data directory: $FP_HOME, else $XDG_DATA_HOME/freeproxy,
# else ~/.local/share/freeproxy.
if [ -z "${FP_HOME:-}" ] && [ -f "$(dirname -- "$0")/.fp-home" ]; then
    IFS= read -r FP_HOME <"$(dirname -- "$0")/.fp-home" || true
fi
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
FP_HOME=$(CDPATH= cd -- "$FP_HOME" && pwd -P)
export FP_HOME
export UV_CACHE_DIR="$FP_HOME/uv-cache"
export UV_PYTHON_INSTALL_DIR="$FP_HOME/python"
# Keep tokens and browser profiles private.  The directory is empty until the
# first `freeproxy-auth login`; creating it now matches the documented layout.
mkdir -p "$FP_HOME/secrets"
chmod 700 "$FP_HOME/secrets" 2>/dev/null || true
mkdir -p "$FP_HOME/state"
chmod 700 "$FP_HOME/state" 2>/dev/null || true

# Seed the user configuration once, without overwriting later edits.
if [ "$ROOT" != "$FP_HOME" ]; then
    if [ ! -d "$FP_HOME/config" ] && [ -d "$ROOT/config" ]; then
        cp -R "$ROOT/config" "$FP_HOME/config"
    fi
    if [ ! -d "$FP_HOME/examples" ] && [ -d "$ROOT/examples" ]; then
        cp -R "$ROOT/examples" "$FP_HOME/examples"
    fi
fi
if [ ! -f "$FP_HOME/.env.example" ] && [ -f "$ROOT/.env.example" ]; then
    cp "$ROOT/.env.example" "$FP_HOME/.env.example"
fi

# Python derives the providers file and auth paths from FP_HOME when they are
# unset, so do not export portable defaults here: process variables win over
# $FP_HOME/.env and would make values configured there silently ignored.
#
# Playwright itself reads only the process environment. Honour an explicit
# process override first, then a non-blank PLAYWRIGHT_BROWSERS_PATH from
# $FP_HOME/.env (parsed as one key=value line, never sourced), and only then
# fall back to the bundled or per-home browser directory.
if [ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ] && [ -f "$FP_HOME/.env" ]; then
    CR=$(printf '\r')
    TAB=$(printf '\t')
    while IFS= read -r dotenv_line || [ -n "$dotenv_line" ]; do
        dotenv_line=${dotenv_line%"$CR"}
        while :; do
            case "$dotenv_line" in
                " "*|"$TAB"*) dotenv_line=${dotenv_line#?} ;;
                *) break ;;
            esac
        done
        case "$dotenv_line" in
            export\ *) dotenv_line=${dotenv_line#export} ;;
        esac
        while :; do
            case "$dotenv_line" in
                " "*|"$TAB"*) dotenv_line=${dotenv_line#?} ;;
                *) break ;;
            esac
        done
        case "$dotenv_line" in
            PLAYWRIGHT_BROWSERS_PATH=*)
                dotenv_value=${dotenv_line#PLAYWRIGHT_BROWSERS_PATH=}
                while :; do
                    case "$dotenv_value" in
                        " "*|"$TAB"*) dotenv_value=${dotenv_value#?} ;;
                        *) break ;;
                    esac
                done
                while :; do
                    case "$dotenv_value" in
                        *" "|*"$TAB") dotenv_value=${dotenv_value%?} ;;
                        *) break ;;
                    esac
                done
                case "$dotenv_value" in
                    \"*\"|\'*\')
                        dotenv_value=${dotenv_value#?}
                        dotenv_value=${dotenv_value%?}
                        ;;
                esac
                if [ -n "$dotenv_value" ]; then
                    PLAYWRIGHT_BROWSERS_PATH="$dotenv_value"
                    break
                fi
                ;;
        esac
    done <"$FP_HOME/.env"
fi
if [ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ]; then
    if [ -d "$ROOT/ms-playwright" ]; then
        PLAYWRIGHT_BROWSERS_PATH="$ROOT/ms-playwright"
    else
        PLAYWRIGHT_BROWSERS_PATH="$FP_HOME/ms-playwright"
    fi
fi
export PLAYWRIGHT_BROWSERS_PATH

# Use only the bundled, version-pinned binary unless the user explicitly
# supplies a trusted executable.
UV="${FP_UV:-$ROOT/uv}"
if [ -z "$UV" ] || [ ! -x "$UV" ]; then
    echo "FreeProxyAPI: bundled uv is missing or unusable. Re-extract the archive, or set FP_UV to a trusted uv executable." >&2
    exit 1
fi
case "$UV" in
    /*) ;;
    *) UV="$(CDPATH= cd -- "$(dirname -- "$UV")" && pwd -P)/$(basename -- "$UV")" ;;
esac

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

echo "FreeProxyAPI: checking the hash-locked gateway dependencies ..." >&2
(cd "$ROOT" && "$UV" pip sync --require-hashes --only-binary=:all: --python "$PYTHON" requirements.txt)

if [ -n "${FREEPROXY_BROWSER:-}" ]; then
    echo "FreeProxyAPI: installing Chromium for Qwen into $PLAYWRIGHT_BROWSERS_PATH ..." >&2
    "$PYTHON" -m playwright install chromium
    echo "FreeProxyAPI: Chromium installed." >&2
    exit 0
fi

cd "$FP_HOME"
exec "$PYTHON" -m "$MODULE" "$@"
