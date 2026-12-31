#!/usr/bin/env bash
# Clover Droid plugin — dispatcher from droid/hooks/hooks.json to the binary's
# Droid-native droid-* subcommands (cmd/clover-hook/agent_droid.go).
#
# Droid blocks the event on exit 2 and shows the user a hook error on any other
# non-zero exit. So this script never execs the binary and always ends in exit
# 0 — a crashed binary must leave the developer's session alone. The only
# stdout is the binary's own; setup chatter goes to stderr, because Droid reads
# stdout as hook output (and adds SessionStart's to the model's context).
#
# Droid sets DROID_PLUGIN_ROOT/DATA (and CLAUDE_* aliases) for plugin hooks.
# The shared setup.sh and binary read the CLAUDE_* names, so they are mapped
# here rather than assumed: a Droid started from inside a Claude Code session
# would otherwise inherit Claude's.

SUB="${1:-}"
# When this launcher started, so the binary's hook_duration log line can report
# the time spent here before it ran (since_launch_ms). Only bash 5 has the clock
# for it ($EPOCHREALTIME); macOS's bash 3.2 reports nothing rather than fork date
# on every hook for a value up to a second high.
if [ -n "${EPOCHREALTIME:-}" ]; then export CLOVER_HOOK_LAUNCHED_AT="$EPOCHREALTIME"; else unset CLOVER_HOOK_LAUNCHED_AT; fi
case "$SUB" in
  setup|check-update|session-baseline|log-prompt|review-plan|should-review-plan|snapshot-working-tree|mark-session-edit|stop-implementation-review) ;;
  *) echo "clover(droid): unknown subcommand '${SUB}', fail-open" >&2; exit 0 ;;
esac

ROOT="${DROID_PLUGIN_ROOT:-$(cd -P "$(dirname "$0")/../.." && pwd -P)}"
DATA="${DROID_PLUGIN_DATA:-}"
if [ -z "$DATA" ]; then
  echo "clover(droid): fail-open (plugin data directory missing)" >&2
  exit 0
fi
export CLAUDE_PLUGIN_ROOT="$ROOT" CLAUDE_PLUGIN_DATA="$DATA"

# Deploy the verified bundled binary when it is missing or the tree is newer —
# on the first hook of a session (Droid runs SessionStart's hooks in parallel,
# so any may get here first) and after `droid plugin update` replaced the tree.
# Running a copy from the data dir means an update never swaps the executable
# under a hook that is mid-review.
EXE_SUFFIX=""
case "$(uname -s | tr '[:upper:]' '[:lower:]')" in
  mingw*|msys*|cygwin*|windows_nt*) EXE_SUFFIX=".exe" ;;
esac
BINARY="${DATA}/bin/clover-hook${EXE_SUFFIX}"
PLUGIN_VERSION=$(grep -o '"version"[[:space:]]*:[[:space:]]*"[^"]*"' "${ROOT}/.claude-plugin/plugin.json" 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
plugin_is_newer() {
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}
if [ ! -x "$BINARY" ] || plugin_is_newer "$PLUGIN_VERSION" "$(cat "${DATA}/bin/.version" 2>/dev/null)"; then
  CLOVER_SKIP_CLAUDE_REGISTRY=1 bash "${ROOT}/claude/scripts/setup.sh" >&2
fi
if [ ! -x "$BINARY" ]; then
  echo "clover(droid): fail-open (binary missing) bin=${BINARY}" >&2
  exit 0
fi

# Credentials: the environment Droid was started with, else what configure.sh
# wrote. Sourced only when absent, so an env.sh can never shadow a
# fleet-managed value.
if [ -z "${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID:-${CAS_CLOVER_PLUGIN_CLIENT_ID:-}}" ]; then
  # shellcheck disable=SC1091
  . "${DATA}/env.sh" 2>/dev/null
fi

"$BINARY" "droid-${SUB}"
exit 0
