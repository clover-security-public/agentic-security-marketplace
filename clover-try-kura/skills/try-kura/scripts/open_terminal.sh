#!/usr/bin/env bash
# Opens a new terminal window that runs one try-kura session script.
#
#   open_terminal.sh <session script> [<title>]
#   open_terminal.sh --close <window file>
#
# macOS: iTerm when it is the terminal in use (TERM_PROGRAM, or running),
# otherwise Terminal, through osascript (the first time, macOS asks to let the
# caller control that app). Linux with a display: the first of
# x-terminal-emulator, gnome-terminal, konsole and xterm. Exits non-zero when no
# window could be opened, so the caller can print the command instead.
#
# One window per run: an app that was not running opens a window when it
# launches, so the command runs there instead of in a second one, but only when
# that is the app's only window, with one idle tab, not marked "Restored session:"
# (Terminal's restored windows): the user's own windows are not reused, and the
# run gets a new window of its own. iTerm marks no restored window, so a single
# restored one-tab iTerm window can still be taken for the launch window. The command
# ends with `&& exit`, so the window's shell is gone once the session ends well;
# a failed one keeps its window and its error. On macOS the new window's id and
# the run's own tab (Terminal: its tty; iTerm: its session id) go to
# <session script>.window ("<app> <window id> <tab>"), and `--close <window file>`
# closes that window only while its one tab is still the run's (the runner calls
# it after a session that ended well; without the file the window stays open).
# TRY_KURA_UNAME overrides `uname` (tests).
set -u

if [ "${1:-}" = --close ]; then
  FILE="${2:?usage: open_terminal.sh --close <window file>}"
  read -r APP WID TAB _ < "$FILE" 2>/dev/null || exit 0
  rm -f "$FILE"
  # Only an app this script opens, a numeric window id and the run's own tab (Terminal: its tty; iTerm: its
  # session id) ever reach osascript.
  case "$APP" in Terminal|iTerm) ;; *) exit 0 ;; esac
  case "$WID" in ''|*[!0-9]*) exit 0 ;; esac
  case "$APP:$TAB" in
    Terminal:/dev/ttys[0-9]*) case "${TAB#/dev/ttys}" in *[!0-9]*) exit 0 ;; esac ;;
    iTerm:?*) case "$TAB" in *[!A-Za-z0-9-]*) exit 0 ;; esac ;;
    *) exit 0 ;;
  esac
  command -v osascript >/dev/null 2>&1 || exit 0
  # An app that already quit (its last window closed) is not relaunched to close nothing. The window closes
  # only while its one tab (and pane) is still the run's own and idle: a tab or pane the user added, or one
  # left after the run's own was removed, keeps it open.
  if [ "$APP" = iTerm ]; then
    ONLY_RUN="(count of tabs of w) = 1 and (count of sessions of current tab of w) = 1 and (id of current session of current tab of w) is \"$TAB\""
  else
    ONLY_RUN="(count of tabs of w) = 1 and not (busy of tab 1 of w) and (tty of tab 1 of w) is \"$TAB\""
  fi
  osascript -e "if application \"$APP\" is running then" \
    -e "tell application \"$APP\"" \
    -e "repeat with w in (every window whose id is $WID)" \
    -e "if $ONLY_RUN then close w" \
    -e 'end repeat' \
    -e 'end tell' \
    -e 'end if' >/dev/null 2>&1
  exit 0
fi

SCRIPT="${1:?usage: open_terminal.sh <session script> [<title>]}"
TITLE="${2:-try-kura}"
OS="${TRY_KURA_UNAME:-$(uname)}"

# AppleScript string literal of a shell command that runs the script: the path
# is shell-quoted (%q), so a $, ` or " in it stays literal.
applescript_string() {
  local cmd
  cmd="bash $(printf %q "$1") && exit"
  cmd="${cmd//\\/\\\\}"
  cmd="${cmd//\"/\\\"}"
  printf '"%s"' "$cmd"
}

if [ "$OS" = Darwin ]; then
  command -v osascript >/dev/null 2>&1 || exit 1
  CMD="$(applescript_string "$SCRIPT")"
  # The app's launch window, waited for up to 5s; a running app gets a window of the run's own.
  if [ "${TERM_PROGRAM:-}" = iTerm.app ] || { [ "${TERM_PROGRAM:-}" != Apple_Terminal ] && pgrep -xq iTerm2 2>/dev/null; }; then
    APP=iTerm
    WID="$(osascript -e 'set wasRunning to application "iTerm" is running' \
      -e 'tell application "iTerm"' \
      -e 'activate' \
      -e 'if not wasRunning then' \
      -e 'repeat 50 times' \
      -e 'if (count of windows) > 0 then exit repeat' \
      -e 'delay 0.1' \
      -e 'end repeat' \
      -e 'end if' \
      -e 'set reuse to false' \
      -e 'if (not wasRunning) and (count of windows) = 1 then set reuse to ((count of tabs of current window) = 1 and (count of sessions of current tab of current window) = 1)' \
      -e 'if reuse then' \
      -e 'set newWindow to current window' \
      -e 'else' \
      -e 'set newWindow to (create window with default profile)' \
      -e 'end if' \
      -e "tell current session of newWindow to write text $CMD" \
      -e 'try' \
      -e 'return ((id of newWindow) as text) & " " & (id of current session of newWindow)' \
      -e 'on error' \
      -e 'return ""' \
      -e 'end try' \
      -e 'end tell')" || exit 1
  else
    APP=Terminal
    WID="$(osascript -e 'set wasRunning to application "Terminal" is running' \
      -e 'tell application "Terminal"' \
      -e 'if not wasRunning then' \
      -e 'activate' \
      -e 'repeat 50 times' \
      -e 'if (count of windows) > 0 then exit repeat' \
      -e 'delay 0.1' \
      -e 'end repeat' \
      -e 'end if' \
      -e 'set reuse to false' \
      -e 'if (not wasRunning) and (count of windows) = 1 then set reuse to ((count of tabs of window 1) = 1 and not (busy of tab 1 of window 1))' \
      -e 'if reuse then set reuse to not ((history of tab 1 of window 1) contains "Restored session:")' \
      -e 'if reuse then' \
      -e "set newTab to do script $CMD in window 1" \
      -e 'else' \
      -e "set newTab to do script $CMD" \
      -e 'end if' \
      -e 'activate' \
      -e 'try' \
      -e 'return ((id of (first window whose tabs contains newTab)) as text) & " " & (tty of newTab)' \
      -e 'on error' \
      -e 'return ""' \
      -e 'end try' \
      -e 'end tell')" || exit 1
  fi
  # "<window id> <tab>": kept only when both came back (the window then stays open on its own otherwise).
  read -r WIN TAB _ <<< "$WID"
  case "$WIN" in ''|*[!0-9]*) ;; *) [ -n "${TAB:-}" ] && printf '%s %s %s\n' "$APP" "$WIN" "$TAB" > "$SCRIPT.window" ;; esac
  exit 0
fi

if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  if command -v x-terminal-emulator >/dev/null 2>&1; then
    x-terminal-emulator -T "$TITLE" -e bash "$SCRIPT" >/dev/null 2>&1 & exit 0
  elif command -v gnome-terminal >/dev/null 2>&1; then
    gnome-terminal --title="$TITLE" -- bash "$SCRIPT" >/dev/null 2>&1 & exit 0
  elif command -v konsole >/dev/null 2>&1; then
    konsole -p tabtitle="$TITLE" -e bash "$SCRIPT" >/dev/null 2>&1 & exit 0
  elif command -v xterm >/dev/null 2>&1; then
    xterm -T "$TITLE" -e bash "$SCRIPT" >/dev/null 2>&1 & exit 0
  fi
fi
exit 1
