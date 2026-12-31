#!/bin/sh
# Usage: assets/source/render.sh OUT_DIR. Writes overview-{light,dark}.png with a transparent background.
# Needs macOS, python3 and Chrome; CHROME overrides the browser binary.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
out=$(mkdir -p "$1" && cd "$1" && pwd)
chrome=${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 "$here/make_diagram.py" "$work"
for theme in light dark; do
  "$chrome" --headless=new --disable-gpu --hide-scrollbars --virtual-time-budget=1500 \
    --user-data-dir="$work/profile-$theme" --force-device-scale-factor=2 \
    --default-background-color=00000000 --window-size=1280,1150 \
    --screenshot="$work/overview-$theme.png" "file://$work/overview-$theme.svg" >"$work/chrome.log" 2>&1 &&
    [ -s "$work/overview-$theme.png" ] || { cat "$work/chrome.log" >&2; echo "no picture for $theme" >&2; exit 1; }
  # Some Chrome builds draw less than the window height, so the window is taller than the picture.
  sips --cropToHeightWidth 1900 2560 --cropOffset 1 0 "$work/overview-$theme.png" >/dev/null
done
mv "$work/overview-light.png" "$work/overview-dark.png" "$out/"
