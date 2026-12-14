#!/usr/bin/env bash
# Claude Code parses a PreToolUse hook's stdout as one JSON value. When the
# launcher redeploys a stale binary it runs setup.sh first, and anything setup
# prints there lands ahead of the binary's deny: the decision no longer parses,
# Claude Code ignores it, and an unreviewed plan goes through. Whatever setup
# says must reach stderr, never the decision channel.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAUNCHER="$ROOT/claude/scripts/run-hook.sh"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT

command -v jq >/dev/null || { echo "claude-launcher.sh: jq is required" >&2; exit 2; }

DENY='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"plan stores secrets in plaintext"}}'

FAILED=0
fail() { echo "FAIL: $*" >&2; FAILED=1; }

# new_case <name> <plugin version> — a plugin tree newer than the deployed
# binary, so the launcher takes its redeploy path, and a deployed binary that
# denies.
new_case() {
  CASE="$TEST_DIR/$1"
  PLUGIN_ROOT="$CASE/plugin"
  DATA="$CASE/data"
  TEST_HOME="$CASE/home"
  mkdir -p "$PLUGIN_ROOT/.claude-plugin" "$PLUGIN_ROOT/claude/scripts" "$DATA/bin" "$TEST_HOME/.claude/plugins"
  printf '{"name":"clover","version":"%s"}\n' "$2" > "$PLUGIN_ROOT/.claude-plugin/plugin.json"
  printf '#!/bin/sh\ncat >/dev/null\nprintf '"'"'%%s\\n'"'"' '"'"'%s'"'"'\n' "$DENY" > "$DATA/bin/clover-hook"
  chmod +x "$DATA/bin/clover-hook"
  echo "0.0.1" > "$DATA/bin/.version"
}

run_launcher() {
  set +e
  OUT="$(printf '{"tool_name":"ExitPlanMode"}' | \
    env HOME="$TEST_HOME" CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" CLAUDE_PLUGIN_DATA="$DATA" \
      bash "$LAUNCHER" review-plan 2>/dev/null)"
  RC=$?
  set -e
}

assert_deny_is_the_only_output() {
  local label="$1"
  [ "$RC" = "0" ] || fail "$label — exit $RC, want 0"
  if ! printf '%s' "$OUT" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null 2>&1; then
    fail "$label — stdout is not the binary's deny alone, Claude Code would drop the decision: '$OUT'"
  fi
}

# A setup.sh that talks on stdout: the launcher's contract, whatever setup says.
new_case chatty-setup "9.9.9-local"
printf '#!/bin/sh\necho "setup: redeploying the hook binary"\n' > "$PLUGIN_ROOT/claude/scripts/setup.sh"
run_launcher
assert_deny_is_the_only_output "redeploy with a setup.sh that prints to stdout"

# The real setup.sh with a corrupt plugin registry: its self-heal reports on
# stdout. A -local tree never downloads, so the deny comes from the old binary.
if command -v python3 >/dev/null; then
  new_case registry-self-heal "9.9.9-local"
  cp "$ROOT/claude/scripts/setup.sh" "$PLUGIN_ROOT/claude/scripts/setup.sh"
  echo "not json" > "$TEST_HOME/.claude/plugins/installed_plugins.json"
  run_launcher
  assert_deny_is_the_only_output "redeploy whose registry self-heal reports a corrupt registry"
fi

# --- Grok Build (formerly Cursor) runs an imported Claude plugin's hooks with
# its own payload, which carries cursor_version; Claude Code never sends it.
# The Cursor plugin owns Grok, so the Claude launcher, and setup.sh, leave such
# a call alone: no output, exit 0, no binary, no setup, no env.sh.

# grok_case <name> — a current deployed binary (no redeploy) that records its
# runs, and an env.sh that records being sourced. Asked json-has-key, the
# binary answers MOCK_HAS_KEY (0: a top-level key, 3: none, 1: an older binary
# without the command).
grok_case() {
  new_case "$1" "0.0.1"
  printf '#!/bin/sh\nif [ "$1" = json-has-key ]; then cat >/dev/null; exit "${MOCK_HAS_KEY:-0}"; fi\ncat >/dev/null\necho ran >> "%s/ran"\necho "{}"\n' "$CASE" > "$DATA/bin/clover-hook"
  printf 'echo sourced >> "%s/sourced"\n' "$CASE" > "$DATA/env.sh"
  printf '#!/bin/sh\necho setup >> "%s/setup"\n' "$CASE" > "$PLUGIN_ROOT/claude/scripts/setup.sh"
  printf '{"plugins":{"clover@clover-security":[{}]}}\n' > "$TEST_HOME/.claude/plugins/installed_plugins.json"
}
run_launcher_with() {
  set +e
  OUT="$(printf '%s' "$1" | env MOCK_HAS_KEY="${MOCK_HAS_KEY:-0}" HOME="$TEST_HOME" CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" CLAUDE_PLUGIN_DATA="$DATA" \
    bash "$LAUNCHER" "$2" 2>/dev/null)"
  RC=$?
  set -e
}

for payload in \
  '{"conversation_id":"c1","hook_event_name":"beforeSubmitPrompt","cursor_version":"3.33.38","prompt":"hi"}' \
  '{"hook_event_name": "stop", "cursor_version" : "headless"}'; do
  for sub in log-prompt review-plan should-review-plan snapshot-working-tree mark-session-edit stop-implementation-review session-baseline check-update; do
    grok_case "grok-$sub"
    run_launcher_with "$payload" "$sub"
    [ "$RC" = 0 ] && [ -z "$OUT" ] || fail "grok $sub: exit $RC, output '$OUT'; want exit 0 and nothing"
    [ ! -e "$CASE/ran" ] || fail "grok $sub: the binary ran"
    [ ! -e "$CASE/sourced" ] || fail "grok $sub: env.sh was sourced"
    [ ! -e "$CASE/setup" ] || fail "grok $sub: setup.sh ran"
  done
done

# Real Claude Code never sends the key; a payload that merely quotes it (a file
# under review, a prompt) is still a Claude payload, reviewed as before, with
# its payload intact.
grok_case claude-quotes-the-key
CLAUDE_PAYLOAD='{"session_id":"s1","hook_event_name":"PostToolUse","tool_response":{"content":"payload[\"cursor_version\"] = \"3.3\""}}'
printf '#!/bin/sh\ncat > "%s/stdin"\necho "{}"\n' "$CASE" > "$DATA/bin/clover-hook"
run_launcher_with "$CLAUDE_PAYLOAD" mark-session-edit
[ "$RC" = 0 ] && [ "$OUT" = "{}" ] || fail "claude payload: exit $RC, output '$OUT'; want the binary's output"
[ "$(cat "$CASE/stdin" 2>/dev/null)" = "$CLAUDE_PAYLOAD" ] || fail "claude payload: the binary got '$(cat "$CASE/stdin" 2>/dev/null)'"

# The regex flags any "cursor_version" key, nested ones too; the binary then
# decides: a key nested in a Claude tool's own input is a Claude payload, run
# as before. A binary too old to answer leaves the regex's verdict standing.
grok_case claude-nested-key
NESTED='{"session_id":"s1","hook_event_name":"PreToolUse","tool_input":{"cursor_version":"1"}}'
MOCK_HAS_KEY=3 run_launcher_with "$NESTED" log-prompt
[ "$RC" = 0 ] && [ "$OUT" = "{}" ] || fail "nested key: exit $RC, output '$OUT'; want the binary's output"
[ -e "$CASE/ran" ] || fail "nested key: the binary never ran the hook"
grok_case grok-old-binary
MOCK_HAS_KEY=1 run_launcher_with '{"cursor_version":"3.33.38"}' log-prompt
[ "$RC" = 0 ] && [ -z "$OUT" ] && [ ! -e "$CASE/ran" ] || fail "grok with an older binary: exit $RC, output '$OUT'"

# setup.sh, Claude's SessionStart entry, leaves a Grok call alone too. Its
# payload has no nested objects (session id, paths, source, model), so the
# regex alone decides there.
grok_case grok-setup
cp "$ROOT/claude/scripts/setup.sh" "$PLUGIN_ROOT/claude/scripts/setup.sh"
set +e
OUT="$(printf '{"hook_event_name":"sessionStart","cursor_version":"3.33.38"}' | env HOME="$TEST_HOME" \
  CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" CLAUDE_PLUGIN_DATA="$CASE/fresh-data" bash "$PLUGIN_ROOT/claude/scripts/setup.sh" 2>/dev/null)"
RC=$?
set -e
[ "$RC" = 0 ] && [ -z "$OUT" ] || fail "grok setup: exit $RC, output '$OUT'"
[ ! -e "$CASE/fresh-data" ] || fail "grok setup: setup.sh created the data dir"

# --- Without CLAUDE_PLUGIN_DATA (skill-scoped hooks), the launcher uses this
# install's own data dir, ~/.claude/plugins/data/<name>-<marketplace>, never
# the first *clover* dir: that may be another channel's, with its own binary
# and credentials.
data_case() {
  new_case "$1" "$2"
  local dir
  for dir in clover-clover-security clover-clover-security-beta; do
    mkdir -p "$TEST_HOME/.claude/plugins/data/$dir/bin"
    printf '#!/bin/sh\ncat >/dev/null\necho "{\\"ran\\":\\"%s\\"}"\n' "$dir" > "$TEST_HOME/.claude/plugins/data/$dir/bin/clover-hook"
    chmod +x "$TEST_HOME/.claude/plugins/data/$dir/bin/clover-hook"
    echo "$2" > "$TEST_HOME/.claude/plugins/data/$dir/bin/.version"
    printf 'echo "%s" >> "%s/sourced"\n' "$dir" "$CASE" > "$TEST_HOME/.claude/plugins/data/$dir/env.sh"
  done
  printf '#!/bin/sh\n' > "$PLUGIN_ROOT/claude/scripts/setup.sh"
  printf '{"plugins":{"clover@clover-security":[{}],"clover@clover-security-beta":[{}]}}\n' > "$TEST_HOME/.claude/plugins/installed_plugins.json"
}
run_without_data() {
  set +e
  OUT="$(printf '{"session_id":"s1"}' | env -u CLAUDE_PLUGIN_DATA HOME="$TEST_HOME" CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" \
    bash "$LAUNCHER" log-prompt 2>/dev/null)"
  RC=$?
  set -e
}
data_case beta-install "1.2.3-beta.1"
run_without_data
[ "$OUT" = '{"ran":"clover-clover-security-beta"}' ] || fail "beta install without CLAUDE_PLUGIN_DATA ran '$OUT', want its own binary"
[ "$(cat "$CASE/sourced" 2>/dev/null)" = clover-clover-security-beta ] || fail "beta install sourced '$(cat "$CASE/sourced" 2>/dev/null)'"
data_case public-install "1.2.3"
run_without_data
[ "$OUT" = '{"ran":"clover-clover-security"}' ] || fail "public install without CLAUDE_PLUGIN_DATA ran '$OUT', want its own binary"
# An install whose own dir does not exist yet never borrows another's.
data_case local-install "1.2.3-local"
run_without_data
case "$OUT" in *ran*) fail "local install without a data dir ran another install's binary: '$OUT'" ;; esac
[ ! -e "$CASE/sourced" ] || fail "local install sourced another install's env.sh: $(cat "$CASE/sourced")"

if [ "$FAILED" != 0 ]; then
  exit 1
fi
echo "claude-launcher.sh: ok"
