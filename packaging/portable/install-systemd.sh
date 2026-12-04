#!/bin/sh
# Install the portable FreeProxyAPI gateway as a systemd --user service.
#
# This only writes below ~/.config/systemd/user and uses `systemctl --user`,
# so it never asks for sudo and never touches system-wide units.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/freeproxy.service"

if [ ! -x "$ROOT/freeproxy" ]; then
    echo "install-systemd: run this from the extracted FreeProxyAPI archive." >&2
    exit 1
fi

if [ -z "${FP_HOME:-}" ]; then
    if [ -n "${XDG_DATA_HOME:-}" ]; then
        FP_HOME="$XDG_DATA_HOME/freeproxy"
    else
        FP_HOME="$HOME/.local/share/freeproxy"
    fi
fi
mkdir -p "$FP_HOME"
FP_HOME=$(CDPATH= cd -- "$FP_HOME" && pwd -P)
chmod 700 "$FP_HOME"

mkdir -p "$UNIT_DIR"
escape_sed() {
    printf '%s\n' "$1" | sed -e 's/[\\&|]/\\&/g'
}

escape_unit_string() {
    printf '%s\n' "$1" |
        sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/%/%%/g'
}

FP_HOME_ENV_SED=$(escape_sed "$(escape_unit_string "$FP_HOME")")
FP_HOME_RW_SED=$(escape_sed "$(escape_unit_string "$FP_HOME")")
LAUNCHER_ENV_SED=$(escape_sed "$(escape_unit_string "$ROOT/freeproxy")")
sed -e 's|@FP_HOME_ENV@|'"$FP_HOME_ENV_SED"'|g' \
    -e 's|@FP_HOME_RW@|'"$FP_HOME_RW_SED"'|g' \
    -e 's|@LAUNCHER_ENV@|'"$LAUNCHER_ENV_SED"'|g' \
    "$ROOT/systemd/freeproxy.service" >"$UNIT"

systemctl --user daemon-reload
systemctl --user enable --now freeproxy.service

echo "Installed $UNIT"
echo "Check it with: systemctl --user status freeproxy.service"
echo "Logs:          journalctl --user -u freeproxy.service -f"
