#!/usr/bin/env bash
# Check the real Tauri launcher window under Xvfb: geometry 1180x780,
# minimum size hint 960x640 and a root-window screenshot.
#
# Usage:
#   xvfb-run -a -s "-screen 0 1440x900x24" \
#     env WEBKIT_DISABLE_COMPOSITING_MODE=1 \
#     bash scripts/check_desktop_window.sh \
#       src-tauri/target/debug/freeproxy-desktop build/desktop-window.png
set -euo pipefail

binary="${1:-src-tauri/target/debug/freeproxy-desktop}"
screenshot="${2:-build/desktop-window.png}"

if [[ ! -x "$binary" ]]; then
  echo "error: desktop binary not found or not executable: $binary" >&2
  exit 1
fi
for tool in xdotool xprop import identify setsid; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "error: required tool not found: $tool" >&2
    exit 1
  fi
done
if [[ -z "${DISPLAY:-}" ]]; then
  echo "error: DISPLAY is not set; run under xvfb-run -a" >&2
  exit 1
fi

work="$(mktemp -d)"
app_pid=""
cleanup() {
  status=$?
  trap - EXIT INT TERM
  if [[ -n "$app_pid" ]] && kill -0 "$app_pid" 2>/dev/null; then
    kill -- "-$app_pid" 2>/dev/null || kill "$app_pid" 2>/dev/null || true
    wait "$app_pid" 2>/dev/null || true
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "$(dirname "$screenshot")"
export FP_HOME="$work/home"
export WEBKIT_DISABLE_COMPOSITING_MODE="${WEBKIT_DISABLE_COMPOSITING_MODE:-1}"
export GDK_BACKEND="${GDK_BACKEND:-x11}"

setsid "$binary" >"$work/app.log" 2>&1 &
app_pid=$!

windows="$(timeout 60 xdotool search --sync --onlyvisible --name "FreeProxyAPI" || true)"
window_id="$(printf '%s\n' "$windows" | head -n 1)"
if [[ -z "$window_id" ]]; then
  echo "error: FreeProxyAPI window did not appear" >&2
  tail -n 50 "$work/app.log" >&2 || true
  exit 1
fi
if ! kill -0 "$app_pid" 2>/dev/null; then
  echo "error: desktop process exited before the window check" >&2
  tail -n 50 "$work/app.log" >&2 || true
  exit 1
fi

geometry="$(xdotool getwindowgeometry --shell "$window_id")"
width="$(printf '%s\n' "$geometry" | sed -n 's/^WIDTH=//p')"
height="$(printf '%s\n' "$geometry" | sed -n 's/^HEIGHT=//p')"
if [[ "$width" != "1180" || "$height" != "780" ]]; then
  echo "error: expected window 1180x780, got ${width:-?}x${height:-?}" >&2
  exit 1
fi
echo "window geometry: ${width}x${height}"

hints="$(xprop -id "$window_id" WM_NORMAL_HINTS || true)"
if ! grep -q "minimum size: 960 by 640" <<<"$hints"; then
  echo "error: expected minimum size 960x640 in WM_NORMAL_HINTS" >&2
  printf '%s\n' "$hints" >&2
  exit 1
fi
echo "minimum size hint: 960x640"

# Bounded wait for the first paint: a blank root is a single color.
painted=0
deadline=$((SECONDS + 10))
while (( SECONDS < deadline )); do
  if import -window root "$work/probe.png" 2>/dev/null; then
    colors="$(identify -format "%k" "$work/probe.png" 2>/dev/null || echo 0)"
    if [[ "${colors:-0}" -gt 1 ]]; then
      painted=1
      echo "window painted (${colors} colors)"
      break
    fi
  fi
  sleep 0.5
done
if [[ "$painted" -ne 1 ]]; then
  echo "error: window did not paint within 10s" >&2
  tail -n 50 "$work/app.log" >&2 || true
  exit 1
fi
sleep 0.5
import -window root "$screenshot"
echo "saved window screenshot: $screenshot"
