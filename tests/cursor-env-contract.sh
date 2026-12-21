#!/usr/bin/env bash
# Grok Build never runs a plugin's sessionStart, so the env setup.sh announces
# (CLAUDE_PLUGIN_DATA, CLOVER_HOOK_BIN) never reaches the later hooks, and the
# self-update check setup.sh runs never runs. The launcher therefore:
#   - exports both itself, for every subcommand, so no binary call (the
#     Claude-dialect log-prompt and review-plan included) keeps its log, token
#     cache or plan state in $TMPDIR;
#   - runs cursor-prompt-check-update beside every prompt (the binary checks
#     once per chat), inside the prompt's cap.
# Its stop tells cursor-stop-plans that it submits the diff itself, so the
# binary starts no stop bridge, and hands the stop entry's --tool-hooks on.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT
command -v jq >/dev/null || { echo "cursor-env-contract.sh: jq is required" >&2; exit 2; }

# A stand-in binary that records each subcommand, the env it got and its stdin.
cat > "$TEST_DIR/clover-hook" <<MOCK
#!/usr/bin/env bash
stdin="\$(cat)"
printf '%s|DATA=%s|BIN=%s|IN=%s\n' "\$1" "\${CLAUDE_PLUGIN_DATA:-}" "\${CLOVER_HOOK_BIN:-}" "\$stdin" >> "$TEST_DIR/calls"
printf '%s|SUBMITS=%s\n' "\$*" "\${CLOVER_CURSOR_STOP_SUBMITS:-}" >> "$TEST_DIR/args"
[ -n "\${MOCK_UPDATE_HANGS:-}" ] && [ "\$1" = cursor-prompt-check-update ] && exec sleep 60
exit 0
MOCK
chmod +x "$TEST_DIR/clover-hook"
mkdir -p "$TEST_DIR/home/.cursor/plugins"

fail() { echo "ERROR: $*" >&2; exit 1; }

PAYLOAD='{"conversation_id":"c1","generation_id":"g1","prompt":"hi","tool_name":"Write","tool_use_id":"t1"}'
run() {
  local sub="$1"; shift
  printf '%s' "$PAYLOAD" |
    env -u CLAUDE_PLUGIN_DATA -u CLAUDE_PLUGIN_ROOT -u CLOVER_STATE_DIR -u CURSOR_PLUGIN_ROOT -u CLOVER_HOOK_DEADLINE \
      HOME="$TEST_DIR/home" CLOVER_HOOK_BIN="$TEST_DIR/clover-hook" \
      CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=id CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=secret \
      "$@" bash "$ROOT/cursor/scripts/run-hook.sh" "$sub"
}

# 1. With no sessionStart env, every binary call of every subcommand gets the
#    state directory and the binary path.
want_data="$TEST_DIR/home/.cursor/clover"
for sub in log-prompt review-plan-stop track-plan-write snapshot-working-tree mark-session-edit; do
  rm -f "$TEST_DIR/calls"
  run "$sub" >/dev/null
  [ -s "$TEST_DIR/calls" ] || fail "$sub: the binary was never called"
  while IFS='|' read -r command data bin _; do
    [ "$data" = "DATA=$want_data" ] || fail "$sub: $command got $data, want DATA=$want_data"
    [ "$bin" = "BIN=$TEST_DIR/clover-hook" ] || fail "$sub: $command got $bin"
  done < "$TEST_DIR/calls"
done

# 2. An env sessionStart did announce, and CLOVER_STATE_DIR, are kept.
rm -f "$TEST_DIR/calls"
run log-prompt CLAUDE_PLUGIN_DATA="$TEST_DIR/announced" >/dev/null
grep -q "^log-prompt|DATA=$TEST_DIR/announced|" "$TEST_DIR/calls" || fail "the announced CLAUDE_PLUGIN_DATA was replaced"
rm -f "$TEST_DIR/calls"
run log-prompt CLOVER_STATE_DIR="$TEST_DIR/moved" >/dev/null
grep -q "^log-prompt|DATA=$TEST_DIR/moved|" "$TEST_DIR/calls" || fail "CLOVER_STATE_DIR was not honoured"

# 3. The prompt runs the update check with the chat's payload.
rm -f "$TEST_DIR/calls"
out="$(run log-prompt)"
[ "$out" = '{"continue":true}' ] || fail "prompt printed '$out'"
grep -qF "cursor-prompt-check-update|DATA=$want_data|BIN=$TEST_DIR/clover-hook|IN=$PAYLOAD" "$TEST_DIR/calls" ||
  fail "the prompt did not hand the update check its payload"

# 4. A check that hangs costs the prompt at most its cap, and it still continues.
start=$(date +%s)
out="$(run log-prompt MOCK_UPDATE_HANGS=1)"
elapsed=$(( $(date +%s) - start ))
[ "$out" = '{"continue":true}' ] || fail "hung check: printed '$out'"
[ "$elapsed" -le 10 ] || fail "hung check: the prompt waited ${elapsed}s, want at most its 8s cap"

# 5. The stop: cursor-stop-plans knows the launcher submits, and the submit
#    gets --tool-hooks only when the stop entry passed it.
stop() {
  rm -f "$TEST_DIR/args"
  printf '%s' "$PAYLOAD" |
    env -u CLAUDE_PLUGIN_DATA -u CLAUDE_PLUGIN_ROOT -u CLOVER_STATE_DIR -u CURSOR_PLUGIN_ROOT -u CLOVER_HOOK_DEADLINE -u CLOVER_CURSOR_STOP_SUBMITS \
      HOME="$TEST_DIR/home" CLOVER_HOOK_BIN="$TEST_DIR/clover-hook" \
      CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=id CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=secret \
      bash "$ROOT/cursor/scripts/run-hook.sh" review-plan-stop "$@" >/dev/null
}
stop --tool-hooks
grep -qx 'cursor-stop-plans|SUBMITS=1' "$TEST_DIR/args" || fail "cursor-stop-plans was not told the stop submits"
grep -qx 'cursor-stop-implementation-review --tool-hooks|SUBMITS=' "$TEST_DIR/args" || fail "the submit did not get --tool-hooks: $(cat "$TEST_DIR/args")"
stop
grep -qx 'cursor-stop-implementation-review|SUBMITS=' "$TEST_DIR/args" || fail "a stop entry without --tool-hooks still passed it: $(cat "$TEST_DIR/args")"

echo "cursor env contract: ok"
