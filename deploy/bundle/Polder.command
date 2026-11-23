#!/bin/sh
# Polder for macOS and Linux (installed bundle): double-click this file in Finder to start Polder
# and open it in your browser. Polder keeps running in the background after the window closes.
# From a terminal in this folder: `./Polder.command stop`, `./Polder.command status`,
# `./Polder.command doctor`.
# Runs the Python that comes with Polder; nothing is downloaded or installed from here.
CDPATH='' cd -- "$(dirname -- "$0")" || exit 1
POLDER_ROOT=$(pwd -P) || exit 1
export POLDER_ROOT
python="$POLDER_ROOT/runtime/python/bin/python3"

# True when $1 holds a control character: an escape sequence or a line break in a folder name
# must not reach the terminal.
has_control() {
  case $1 in
    *[[:cntrl:]]*) return 0 ;;
  esac
  return 1
}

if [ ! -x "$python" ]; then
  if has_control "$python"; then
    printf '%s\n' "Polder is incomplete: its Python is missing. Install Polder again."
  else
    printf 'Polder is incomplete: %s is missing. Install Polder again.\n' "$python"
  fi
  printf 'Press Return to close this window. '
  read -r _
  exit 1
fi

# The system's xattr: the Python package of the same name has another command line. The tests
# of this script run a copy in which this line names a fake.
xattr=/usr/bin/xattr

# macOS kills a downloaded program that Gatekeeper has not allowed (SIGKILL, status 137), and
# Archive Utility marks every file it extracts as downloaded. Blame that mark only when it is
# there AND a run that does nothing is killed too: after a later SIGKILL (out of memory,
# `kill -9`) the bundled Python still starts. This script never removes the mark.
killed_by_quarantine() {
  [ "$(uname -s 2>/dev/null)" = Darwin ] || return 1
  [ -x "$xattr" ] || return 1
  "$xattr" -p com.apple.quarantine "$python" >/dev/null 2>&1 || return 1
  ( "$python" -I -S -c pass >/dev/null 2>&1; exit "$?" ) 2>/dev/null
  [ "$?" -eq 137 ]
}

# True when every entry of this folder comes from the Polder ZIP. The ZIP has no folder of its
# own, so it may have been extracted into a folder that holds other files too. The names are
# the top level of a bundle (tools/build-bundle.py; tools/tests/test_build_bundle.py keeps the
# two in step), and the .DS_Store of Finder.
only_bundle_files() {
  for entry in "$POLDER_ROOT"/* "$POLDER_ROOT"/.[!.]* "$POLDER_ROOT"/..?*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    name=${entry##*/}
    # On a disk without extended attributes (FAT, exFAT), macOS keeps them in "._<name>". That
    # and .DS_Store are plain files: a folder or a link by such a name is not from macOS.
    case $name in .DS_Store | ._?*) [ -f "$entry" ] && [ ! -L "$entry" ] || return 1 ;; esac
    case $name in ._?*) name=${name#._} ;; esac
    case $name in
      Polder.command | bundle.json | runtime | apps | tools | profiles | examples | agents \
        | LICENSE | NOTICE | THIRD-PARTY-LICENSES.md | polder.example.yaml | .DS_Store) ;;
      *) return 1 ;;
    esac
  done
}

# The folder $1 with every link resolved, or nothing when it does not exist.
resolved_folder() {
  (CDPATH='' cd "$1" 2>/dev/null && pwd -P)
}

# True when this folder is one that is never Polder's own: the disk, the home folder, or a
# folder in it where downloads and documents land. Links are resolved first, so a Desktop or
# Documents folder kept in iCloud Drive or OneDrive counts too.
shared_folder() {
  for dir in / /Applications /Users /Users/Shared "${HOME:-/}" "${HOME:-/}/Downloads" \
    "${HOME:-/}/Desktop" "${HOME:-/}/Documents"; do
    [ "$(resolved_folder "$dir")" = "$POLDER_ROOT" ] && return 0
  done
  return 1
}

# Explains the kill and prints the command that removes the mark from this folder. The user
# runs it; this script does not. With -s it leaves the target of a link alone, wherever the link
# points. The command is printed only for a folder that holds nothing but Polder, and never with
# a folder name that has a control character in it.
explain_quarantine() {
  if shared_folder || ! only_bundle_files; then
    printf '%s\n' "" \
      "macOS stopped the Python that comes with Polder: its files carry the quarantine" \
      "mark macOS puts on downloads. Polder is not in a folder of its own. Extract the ZIP" \
      "into a new, empty folder, check the install guide under" \
      "\"macOS: Gatekeeper and quarantine\", and start Polder from there." ""
    return
  fi
  printf '%s\n' "" \
    "macOS stopped the Python that comes with Polder: the files in this folder still" \
    "carry the quarantine mark macOS puts on downloads."
  if has_control "$POLDER_ROOT"; then
    printf '%s\n' \
      "Its folder name contains control characters: rename the folder to ordinary" \
      "characters and start Polder again." ""
    return
  fi
  folder="'$(printf '%s' "$POLDER_ROOT" | LC_ALL=C sed "s/'/'\\\\''/g")'"
  printf '%s\n' \
    "First check the checksum of the ZIP (install guide, \"macOS: Gatekeeper and quarantine\")." \
    "Then remove the mark from this folder only (it switches off the download check for every" \
    "file in it), and start Polder again:" "" \
    "  /usr/bin/xattr -drs com.apple.quarantine $folder" ""
}

# Without a command (a double-click, or only options such as --no-browser): start.
case "${1:-}" in
  start | stop | status | index | logs | doctor) ;;
  *) set -- start "$@" ;;
esac

# -I: the launcher ignores PYTHON* variables, the user's site-packages, and this folder
# on sys.path; it starts run-all with -E -s and every service with -I, for the same reason.
# A killed launcher makes the shell that waits for it report "<path of this script>: line N:
# ... Killed: 9", with the folder name raw, escape sequences included. That shell is the outer
# subshell, whose stderr goes nowhere; the launcher writes to the real stderr through fd 3. The
# inner subshell sets that up with exec: dash reports on the stderr of a command's own
# redirections, so the shell that waits must not redirect the launcher itself.
exec 3>&2
( ( exec "$python" -I -m polder_launcher.cli "$@" 2>&3 3>&- ); exit "$?" ) 2>/dev/null
status=$?
exec 3>&-
if [ "$status" -eq 137 ] && killed_by_quarantine; then
  explain_quarantine
elif [ "$status" -gt 128 ] && [ "$status" -ne 130 ]; then
  # A signal (status 128 + its number) ended the launcher; 130 is Ctrl-C, which the user chose.
  printf '\nPolder stopped unexpectedly (signal %s).\n\n' "$((status - 128))"
fi
if [ "$status" -ne 0 ]; then
  printf 'Press Return to close this window. '
  read -r _
fi
exit "$status"
