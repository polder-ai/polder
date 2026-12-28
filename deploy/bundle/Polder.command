#!/bin/sh
# Polder for macOS and Linux (installed bundle): double-click this file in Finder to start Polder
# and open it in your browser. Polder keeps running in the background after the window closes;
# on macOS its status icon shows in the menu bar (`./Polder.command start --no-tray` starts it
# without the icon). From a terminal in this folder: `./Polder.command stop`,
# `./Polder.command status`, `./Polder.command doctor`, `./Polder.command diagnostics` (the
# redacted report for a bug report), `./Polder.command tray` (show the icon again; `tray
# --autostart on` opens it at login).
# Runs the Python that comes with Polder; nothing is downloaded or installed from here.
CDPATH='' cd -- "$(dirname -- "$0")" || exit 1
POLDER_ROOT=$(pwd -P) || exit 1
export POLDER_ROOT
python="$POLDER_ROOT/runtime/python/bin/python3"

# True when $1 holds a control character: an escape sequence or a line break in a path must not
# reach the terminal. In a UTF-8 locale, bash's [[:cntrl:]] also matches other invisible format
# characters; that errs on the safe side. Also true for the Unicode characters a terminal may act
# on or that make a name read differently (UTF-8): C1 controls U+0080-U+009F, U+2028 and U+2029,
# and the bidi controls U+061C, U+200E, U+200F, U+202A-U+202E and U+2066-U+2069. Other non-ASCII
# names are fine. For these, od prints the bytes as octal text, so no shell's locale or byte
# handling plays a part in finding them; if od fails, the path counts as one with a control
# character. Valid UTF-8 is assumed; invalid bytes are possible only on Linux and reach only the
# missing-Python message.
has_control() {
  case $1 in
    *[[:cntrl:]]*) return 0 ;;
  esac
  bytes=$(printf '%s' "$1" | LC_ALL=C od -An -v -to1) || return 0
  # od starts a new line every 16 bytes; joined again, every byte has a space on both sides.
  bytes=" $(printf '%s ' $bytes)"
  case $bytes in
    *" 302 2"[0-3][0-7]" "* | *" 342 200 25"[0-6]" "* \
      | *" 342 201 24"[67]" "* | *" 342 201 25"[01]" "* \
      | *" 330 234 "* | *" 342 200 21"[67]" "*) return 0 ;;
  esac
  return 1
}

# Without a command (a double-click, or only options such as --no-browser): start.
implied_start=
case "${1:-}" in
  start | stop | status | index | logs | doctor | diagnostics | backup | tray) ;;
  *) set -- start "$@"; implied_start=1 ;;
esac

# Keep the window open only after a failed implied start: a double-click window can close at
# once, so the message would be lost. A command typed in a terminal (stop, status, index, logs,
# doctor, diagnostics, backup, tray, or an explicit start) returns at once with its exit code, as
# Polder.cmd does: `status` also exits non-zero when Polder simply is not running, and a script
# that runs it must not wait for Return (#214).
pause_after_failure() {
  [ -n "$implied_start" ] || return 0
  printf 'Press Return to close this window. '
  read -r _
}

if [ ! -x "$python" ]; then
  if has_control "$python"; then
    printf '%s\n' "Polder is incomplete: its Python is missing. Install Polder again."
  else
    printf 'Polder is incomplete: %s is missing. Install Polder again.\n' "$python"
  fi
  pause_after_failure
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

# True on macOS when the files of this folder still carry the quarantine mark. "Open Anyway"
# approves only the one file the user allowed; on macOS 27 the bundled Python then runs, and
# macOS refuses each native library it loads, each with its own dialog (#128). bundle.json is a
# data file that Gatekeeper never approves, so its mark is gone only once the mark was removed
# from the folder. Checked before the Python runs, so no dialog appears at all. A bundle.json
# that is a link is not looked at: the mark of its target says nothing about this folder.
# This holds for unsigned builds only: a notarized bundle runs with the mark, so this check
# must go, or depend on the build, once signed builds ship (ADR 0014).
folder_marked() {
  [ "$(uname -s 2>/dev/null)" = Darwin ] || return 1
  [ -x "$xattr" ] || return 1
  [ -f "$POLDER_ROOT/bundle.json" ] && [ ! -L "$POLDER_ROOT/bundle.json" ] || return 1
  "$xattr" -p com.apple.quarantine "$POLDER_ROOT/bundle.json" >/dev/null 2>&1
}

# True when every entry of this folder comes from the Polder ZIP. The ZIP has no folder of its
# own, so it may have been extracted into a folder that holds other files too. The names are
# the top level of a bundle (tools/build-bundle.py refuses any other top-level name), and the
# .DS_Store of Finder. Only the top level is checked: files added inside a folder Polder ships
# (examples/corpus, or the files of an old install a new ZIP was extracted over) go unnoticed,
# so the install guide asks for a new, empty folder.
only_bundle_files() {
  for entry in "$POLDER_ROOT"/* "$POLDER_ROOT"/.[!.]* "$POLDER_ROOT"/..?*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    name=${entry##*/}
    # On a disk without extended attributes (FAT, exFAT), macOS keeps them in "._<name>". That
    # and .DS_Store are plain files: a folder or a link by such a name is not from macOS.
    case $name in .DS_Store | ._?*) [ -f "$entry" ] && [ ! -L "$entry" ] || return 1 ;; esac
    case $name in ._?*) name=${name#._} ;; esac
    case $name in
      Polder.command | Polder.app | bundle.json | runtime | apps | tools | profiles | examples \
        | agents \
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

# Explains the mark and prints the command that removes it from this folder: after a kill
# ($1 = killed), or before a run that macOS would block ($1 = before). The user runs the
# command; this script does not. With -s it leaves the target of a link alone, wherever the link
# points. The command is printed only for a folder that holds nothing but Polder, and never for
# a folder whose path has a control character in it.
explain_quarantine() {
  if shared_folder || ! only_bundle_files; then
    if [ "$1" = before ]; then
      printf '%s\n' "" \
        "Polder did not start: its files carry the quarantine mark macOS puts on downloads," \
        "and macOS would block its Python and each of its libraries."
    else
      printf '%s\n' "" \
        "macOS stopped the Python that comes with Polder: its files carry the quarantine" \
        "mark macOS puts on downloads."
    fi
    printf '%s\n' \
      "Polder is not in a folder of its own. Extract the ZIP into a new, empty folder, check" \
      "the install guide under \"macOS: Gatekeeper and quarantine\", and start Polder from" \
      "there." ""
    return
  fi
  if [ "$1" = before ]; then
    printf '%s\n' "" \
      "Polder did not start: the files in this folder still carry the quarantine mark macOS" \
      "puts on downloads. macOS would block its Python and then each of its libraries, one" \
      "dialog at a time; \"Open Anyway\" does not get past that."
  else
    printf '%s\n' "" \
      "macOS stopped the Python that comes with Polder: the files in this folder still" \
      "carry the quarantine mark macOS puts on downloads."
  fi
  if has_control "$POLDER_ROOT"; then
    printf '%s\n' \
      "The path of its folder contains control characters: move Polder to a folder whose path" \
      "has only ordinary characters, and start Polder again." ""
    return
  fi
  folder="'$(printf '%s' "$POLDER_ROOT" | LC_ALL=C sed "s/'/'\\\\''/g")'"
  printf '%s\n' \
    "First check the checksum of the ZIP (install guide, \"macOS: Gatekeeper and quarantine\")." \
    "Then remove the mark from this folder only (it switches off the download check for every" \
    "file in it), and start Polder again:" "" \
    "  /usr/bin/xattr -drs com.apple.quarantine $folder" ""
}

# Every command but stop: each loads native modules of the Python. A stop must always be possible.
if [ "$1" != stop ] && folder_marked; then
  explain_quarantine before
  pause_after_failure
  exit 1
fi

# -I: the launcher ignores PYTHON* variables, the user's site-packages, and this folder
# on sys.path; it starts run-all with -E -s and every service with -I, for the same reason.
# A killed launcher makes the shell that waits for it report "<path of this script>: line N:
# ... Killed: 9", with the folder name raw, escape sequences included. That shell is the outer
# subshell, whose stderr goes nowhere; the launcher writes to the real stderr through fd 3. The
# inner subshell sets that up with exec: dash reports on the stderr of a command's own
# redirections, so the shell that waits must not redirect the launcher itself. Python's own
# startup errors and tracebacks, and the shell's message when the bundled Python cannot run at
# all, can still show the folder name raw; that is accepted.
exec 3>&2
( ( exec "$python" -I -m polder_launcher.cli "$@" 2>&3 3>&- ); exit "$?" ) 2>/dev/null
status=$?
exec 3>&-
if [ "$status" -eq 137 ] && killed_by_quarantine; then
  explain_quarantine killed
elif [ "$status" -gt 128 ] && [ "$status" -ne 130 ]; then
  # A signal (status 128 + its number) ended the launcher; 130 is Ctrl-C, which the user chose.
  printf '\nPolder stopped unexpectedly (signal %s).\n\n' "$((status - 128))"
fi
if [ "$status" -ne 0 ]; then pause_after_failure; fi
exit "$status"
