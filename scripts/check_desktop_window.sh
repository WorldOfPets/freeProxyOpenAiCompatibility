#!/usr/bin/env bash
# Check the real Tauri launcher window under Xvfb: pid/title ownership,
# geometry 1180x780, minimum size hint 960x640 and a window-sized screenshot
# with non-trivial content.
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
    for ((i = 0; i < 25; i++)); do
      if ! kill -0 "$app_pid" 2>/dev/null; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "$app_pid" 2>/dev/null; then
      kill -KILL -- "-$app_pid" 2>/dev/null || kill -KILL "$app_pid" 2>/dev/null || true
    fi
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

windows="$(timeout 60 xdotool search --sync --onlyvisible --pid "$app_pid" || true)"
window_id=""
for candidate in $windows; do
  candidate_pid="$(xdotool getwindowpid "$candidate" 2>/dev/null || true)"
  if [[ "$candidate_pid" != "$app_pid" ]]; then
    continue
  fi
  name="$(xprop -id "$candidate" _NET_WM_NAME 2>/dev/null || true)"
  if grep -q "FreeProxyAPI" <<<"$name"; then
    window_id="$candidate"
    break
  fi
done
if [[ -z "$window_id" ]]; then
  echo "error: FreeProxyAPI window for pid $app_pid did not appear" >&2
  tail -n 50 "$work/app.log" >&2 || true
  exit 1
fi
if [[ "$(xdotool getwindowpid "$window_id" 2>/dev/null || true)" != "$app_pid" ]]; then
  echo "error: window $window_id does not belong to pid $app_pid" >&2
  exit 1
fi
if ! kill -0 "$app_pid" 2>/dev/null; then
  echo "error: desktop process exited before the window check" >&2
  tail -n 50 "$work/app.log" >&2 || true
  exit 1
fi
name="$(xprop -id "$window_id" _NET_WM_NAME || true)"
if ! grep -q "FreeProxyAPI" <<<"$name"; then
  echo "error: window title does not contain FreeProxyAPI: $name" >&2
  exit 1
fi
echo "window id: $window_id ($name)"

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

# Bounded wait for the first paint: require substantial window content, not a
# single-color blank frame.
painted=0
deadline=$((SECONDS + 10))
while (( SECONDS < deadline )); do
  if import -window "$window_id" "$work/probe.png" 2>/dev/null; then
    colors="$(identify -format "%k" "$work/probe.png" 2>/dev/null || echo 0)"
    if [[ "${colors:-0}" -gt 64 ]]; then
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
sleep 0.3
import -window "$window_id" "$screenshot"
image_size="$(identify -format "%wx%h" "$screenshot" 2>/dev/null || true)"
if [[ "$image_size" != "1180x780" ]]; then
  echo "error: expected screenshot 1180x780, got ${image_size:-?}" >&2
  exit 1
fi
image_colors="$(identify -format "%k" "$screenshot" 2>/dev/null || echo 0)"
if [[ "${image_colors:-0}" -le 64 ]]; then
  echo "error: screenshot has too few unique colors (${image_colors:-0})" >&2
  exit 1
fi
echo "window screenshot: $screenshot (${image_size}, ${image_colors} colors)"
