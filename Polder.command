#!/bin/sh
# Polder for macOS: double-click this file in Finder to start Polder and open it in your browser.
# Terminal opens for a moment; Polder keeps running in the background after it closes.
# Stop Polder with `uv run polder stop` (or `polder stop` from this folder).
cd "$(dirname "$0")" || exit 1
# Never download anything from here: no Python, no packages (setup does that).
UV_PYTHON_DOWNLOADS=never
export UV_PYTHON_DOWNLOADS

uv_bin=$(command -v uv 2>/dev/null)
for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
  [ -n "$uv_bin" ] && break
  [ -x "$candidate" ] && uv_bin=$candidate
done
if [ -z "$uv_bin" ]; then
  echo "uv was not found. Install it (https://docs.astral.sh/uv/) and run the setup first:"
  echo "  python3 tools/setup.py --profile auto"
  printf 'Press Return to close this window. '
  read -r _
  exit 1
fi

"$uv_bin" run --no-sync --offline polder start "$@"
status=$?
if [ "$status" -ne 0 ]; then
  printf 'Press Return to close this window. '
  read -r _
fi
exit "$status"
