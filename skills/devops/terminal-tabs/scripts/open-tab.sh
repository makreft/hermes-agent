#!/usr/bin/env bash
# Open a new gnome-terminal tab (or window) from inside a running terminal session.
#
# Usage: open-tab.sh [--title TITLE] [--workdir DIR] [--new-window] -- COMMAND [ARGS...]
#
# Why this exists: `gnome-terminal --tab` attaches the new tab to the screen named by the
# inherited GNOME_TERMINAL_SCREEN variable. When that variable is stale (the window that set
# it is closed) or otherwise unresolvable, the client prints
#   "# Error creating terminal: Failed to get screen from object path ..."
# and still exits 0 -- no terminal appears, and no exit code ever tells you. The fix is to
# pass a *fresh* screen, taken from the environment of a live child of gnome-terminal-server.
# With no live tab to borrow from, fall back to a new window with the variable removed.
#
# The script never kills anything and never touches existing tabs.
set -euo pipefail

title="" ; workdir="" ; want_window=0
while [ $# -gt 0 ]; do
  case "$1" in
    --title) title="$2" ; shift 2 ;;
    --workdir) workdir="$2" ; shift 2 ;;
    --new-window) want_window=1 ; shift ;;
    --) shift ; break ;;
    *) echo "unknown option: $1" >&2 ; exit 2 ;;
  esac
done
[ $# -gt 0 ] || { echo "no command given" >&2 ; exit 2 ; }

server="$(pgrep -x 'gnome-terminal-' | head -1 || true)"
[ -n "$server" ] || server="$(pgrep -f '/usr/libexec/gnome-terminal-server' | head -1 || true)"

screen="" ; service=""
if [ -n "$server" ] && [ "$want_window" -eq 0 ]; then
  for kind in $(ps --ppid "$server" -o pid= 2>/dev/null); do
    s="$(tr '\0' '\n' < "/proc/$kind/environ" 2>/dev/null | sed -ne 's/^GNOME_TERMINAL_SCREEN=//p' | head -1)" || s=""
    if [ -n "$s" ]; then
      screen="$s"
      service="$(tr '\0' '\n' < "/proc/$kind/environ" 2>/dev/null | sed -ne 's/^GNOME_TERMINAL_SERVICE=//p' | head -1)" || service=""
      break
    fi
  done
fi

# Always drop inherited GNOME_TERMINAL_* first: an inherited stale value is exactly the
# failure mode this script exists to avoid.
unset GNOME_TERMINAL_SCREEN GNOME_TERMINAL_SERVICE GNOME_TERMINAL_WINDOW 2>/dev/null || true

tab_args=()
[ -n "$title" ] && tab_args+=("--title=$title")
[ -n "$workdir" ] && tab_args+=("--working-directory=$workdir")

if [ -n "$screen" ] && [ "$want_window" -eq 0 ]; then
  env_args=()
  [ -n "$service" ] && env_args+=("GNOME_TERMINAL_SERVICE=$service")
  env "${env_args[@]}" "GNOME_TERMINAL_SCREEN=$screen" \
    gnome-terminal --tab "${tab_args[@]}" -- "$@"
  echo "mode=tab screen=$screen"
else
  env -u GNOME_TERMINAL_SCREEN -u GNOME_TERMINAL_SERVICE -u GNOME_TERMINAL_WINDOW \
    gnome-terminal "${tab_args[@]}" -- "$@"
  echo "mode=window"
fi
