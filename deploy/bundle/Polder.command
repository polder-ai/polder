#!/bin/sh
# Polder for macOS and Linux (installed bundle): double-click this file in Finder to start Polder
# and open it in your browser. Polder keeps running in the background after the window closes.
# From a terminal in this folder: `./Polder.command stop`, `./Polder.command status`,
# `./Polder.command doctor`.
# Runs the Python that comes with Polder; nothing is downloaded or installed from here.
cd "$(dirname "$0")" || exit 1
POLDER_ROOT=$(pwd -P) || exit 1
export POLDER_ROOT
python="$POLDER_ROOT/runtime/python/bin/python3"

if [ ! -x "$python" ]; then
  echo "Polder is incomplete: $python is missing. Install Polder again."
  printf 'Press Return to close this window. '
  read -r _
  exit 1
fi

# Without a command (a double-click, or only options such as --no-browser): start.
case "${1:-}" in
  start | stop | status | index | logs | doctor) ;;
  *) set -- start "$@" ;;
esac

# -I: the launcher ignores PYTHON* variables, the user's site-packages, and this folder
# on sys.path; it starts run-all with -E -s and every service with -I, for the same reason.
"$python" -I -m polder_launcher.cli "$@"
status=$?
if [ "$status" -ne 0 ]; then
  printf 'Press Return to close this window. '
  read -r _
fi
exit "$status"
