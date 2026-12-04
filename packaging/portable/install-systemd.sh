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

mkdir -p "$UNIT_DIR"
sed -e "s|@FP_HOME@|$FP_HOME|g" -e "s|@LAUNCHER@|$ROOT/freeproxy|g" \
    "$ROOT/systemd/freeproxy.service" >"$UNIT"

systemctl --user daemon-reload
systemctl --user enable --now freeproxy.service

echo "Installed $UNIT"
echo "Check it with: systemctl --user status freeproxy.service"
echo "Logs:          journalctl --user -u freeproxy.service -f"
