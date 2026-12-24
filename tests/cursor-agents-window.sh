#!/usr/bin/env bash
# Grok Build's Agents window runs only hooks registered in a hooks.json on disk,
# from a daemon that inherits none of the developer's environment
# (cursor/README.md#agents-window). This locks the launcher side of that:
#   - an entry with --headless-only acts only on the daemon's payload
#     (cursor_version "headless"); in an editor window it is a fail-open no-op,
#     so no event runs twice;
#   - the daemon's hooks take credentials from the plugin's existing "Clover
#     MCP" config, as editor hooks do, and replace half an environment pair;
#     nothing writes a credentials file of its own;
#   - the stable launcher the binary writes hands off to the current tree, and
#     fails open when there is none.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$ROOT/.." && pwd)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT
HOME_DIR="$TEST_DIR/home"
STATE_DIR="$HOME_DIR/.cursor/clover"
mkdir -p "$STATE_DIR"

# A stand-in binary that records its arguments and the credentials it got.
cat > "$TEST_DIR/clover-hook" <<EOF
#!/usr/bin/env bash
stdin="\$(cat)"
# The detached upkeep records what it got before its call: the call line is
# what the test waits for.
[ "\$1" = cursor-agents-window-setup ] && printf '%s' "\$stdin" > "$TEST_DIR/upkeep-stdin" && printf '%s' "\${CURSOR_PLUGIN_ROOT:-}" > "$TEST_DIR/upkeep-root"
[ "\$1" = cursor-prompt-check-update ] && printf '%s' "\${CLOVER_AGENTS_WINDOW_UPKEEP:-}" > "$TEST_DIR/check-upkeep-env"
printf '%s\n' "\$*" >> "$TEST_DIR/calls"
printf '%s' "\${CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL:-}|\${CAS_CLOVER_PLUGIN_SERVER_URL:-}" > "$TEST_DIR/server-url"
case "\$1" in cursor-log-prompt) printf '{"continue":true}\n' ;; esac
printf '%s|%s' "\${CURSOR_PLUGIN_ROOT:-}" "\${CLOVER_STATE_DIR:-}" > "$TEST_DIR/shim-env"
case "\$1" in log-prompt)
  printf '%s/%s' "\${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID:-}" "\${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET:-}" > "$TEST_DIR/creds"
esac
EOF
chmod +x "$TEST_DIR/clover-hook"

expect() {
  if [ "$2" != "$3" ]; then
    echo "ERROR: $1: got '$2', want '$3'" >&2
    exit 1
  fi
}

EDITOR='{"conversation_id":"c1","prompt":"hi","cursor_version":"3.34.14"}'
HEADLESS='{"conversation_id":"c1","prompt":"hi","cursor_version": "headless"}'
QUOTED='{"conversation_id":"c1","prompt":"say \"cursor_version\":\"headless\"","cursor_version":"3.34.14"}'

# hook <payload> <args...>: run run-hook.sh as a hook with an empty environment
# for credentials; prints its stdout.
hook() {
  local payload="$1"
  shift
  rm -f "$TEST_DIR/calls" "$TEST_DIR/creds"
  printf '%s' "$payload" |
    env -u CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID -u CAS_CLOVER_PLUGIN_CLIENT_ID \
      -u CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET -u CAS_CLOVER_PLUGIN_CLIENT_SECRET \
      -u CURSOR_PLUGIN_ROOT -u CLAUDE_PLUGIN_DATA -u CLAUDE_PLUGIN_ROOT -u CLOVER_STATE_DIR \
      HOME="$HOME_DIR" CLOVER_HOOK_BIN="$TEST_DIR/clover-hook" ${HOOK_ENV:-} \
      bash "$ROOT/cursor/scripts/run-hook.sh" "$@"
}
called() { if [ -f "$TEST_DIR/calls" ]; then grep -c -- "^$1" "$TEST_DIR/calls" || true; else echo 0; fi; }

# --- The headless gate ---------------------------------------------------------

expect "gated prompt in an editor window prints carry-on" "$(hook "$EDITOR" log-prompt --headless-only)" '{"continue":true}'
expect "gated prompt in an editor window runs no audit" "$(called log-prompt)" 0
expect "a prompt quoting the key is still an editor payload" "$(hook "$QUOTED" log-prompt --headless-only)" '{"continue":true}'
expect "quoted key: no audit" "$(called log-prompt)" 0
expect "gated stop in an editor window prints nothing" "$(hook "$EDITOR" review-plan-stop --headless-only)" ""
expect "gated stop in an editor window looks for no plans" "$(called cursor-stop-plans)" 0

expect "gated prompt in the Agents window prints carry-on" "$(hook "$HEADLESS" log-prompt --headless-only)" '{"continue":true}'
expect "gated prompt in the Agents window is audited" "$(called log-prompt)" 1
expect "the Agents window does not run the editor upkeep" "$(called cursor-agents-window-setup)" 0

hook "$EDITOR" track-plan-write --headless-only >/dev/null
expect "gated track-plan-write in an editor window records nothing" "$(called cursor-track-plan-write)" 0
hook "$HEADLESS" track-plan-write --headless-only >/dev/null
expect "gated track-plan-write passes the flag on" "$(cat "$TEST_DIR/calls")" "cursor-track-plan-write --headless-only"
hook "$EDITOR" track-plan-write >/dev/null
expect "an ungated track-plan-write passes no flag" "$(cat "$TEST_DIR/calls")" "cursor-track-plan-write"

# The plugin's own hooks (no flag) run in an editor window as before, and their
# prompt hook starts the upkeep in the background. The prompt check is told so:
# under an older run-hook.sh, which sets nothing, the binary runs the upkeep
# there instead.
expect "plugin prompt hook" "$(hook "$EDITOR" log-prompt)" '{"continue":true}'
expect "plugin prompt hook is audited" "$(called log-prompt)" 1
for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(called cursor-agents-window-setup)" = 1 ] && break; sleep 0.2; done
expect "plugin prompt hook runs the upkeep" "$(called cursor-agents-window-setup)" 1
expect "the upkeep gets the prompt's payload" "$(cat "$TEST_DIR/upkeep-stdin")" "$EDITOR"
expect "the upkeep is handed the plugin tree" "$(cat "$TEST_DIR/upkeep-root")" "$ROOT"
expect "the prompt check is told to skip the upkeep" "$(cat "$TEST_DIR/check-upkeep-env")" detached

# Without jq on an editor window's PATH, the prompt still starts the upkeep.
NOJQ_EDITOR="$TEST_DIR/nojq-editor-bin"
mkdir -p "$NOJQ_EDITOR"
for tool in bash cat date dirname uname tr grep sed cut find sort head mkdir mv rm stat id sleep kill env printf; do
  p="$(command -v "$tool" 2>/dev/null)" && case "$p" in /*) ln -sf "$p" "$NOJQ_EDITOR/$tool" ;; esac
done
HOOK_ENV="PATH=$NOJQ_EDITOR" hook "$EDITOR" log-prompt >/dev/null 2>&1
for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(called cursor-agents-window-setup)" = 1 ] && break; sleep 0.2; done
expect "no jq: the editor prompt still runs the upkeep" "$(called cursor-agents-window-setup)" 1

# A missing registration shows the developer nothing: it is reported to Clover
# silently (cursor_agents_window.go).
printf '{"attempted":"missing","attemptedAt":"2026-12-14T00:00:00Z"}' > "$STATE_DIR/agents-window-registration.json"
hook "$EDITOR" log-prompt 2>"$TEST_DIR/stderr" >/dev/null
# Its detached upkeep must not land in a later case's calls.
for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(called cursor-agents-window-setup)" = 1 ] && break; sleep 0.2; done
expect "the upkeep finished before the next case" "$(called cursor-agents-window-setup)" 1
expect "no notice for a missing registration" "$(cat "$TEST_DIR/stderr")" ""
rm -f "$STATE_DIR/agents-window-registration.json"

# A payload past the pipe buffer is still read as the daemon's.
BIG="{\"conversation_id\":\"c1\",\"cursor_version\":\"headless\",\"prompt\":\"$(head -c 200000 /dev/zero | tr '\0' a)\"}"
hook "$BIG" log-prompt --headless-only >/dev/null
expect "a large headless payload is audited" "$(called log-prompt)" 1
# A nested key is not the payload's own version.
hook '{"conversation_id":"c1","tool_input":{"cursor_version":"headless"},"cursor_version":"3.34.14"}' log-prompt --headless-only >/dev/null
expect "a nested cursor_version does not pass the gate" "$(called log-prompt)" 0

# With no jq on the daemon's PATH, its prompt and stop go to the binary's own
# Cursor handlers.
NOJQ="$TEST_DIR/nojq-bin"
mkdir -p "$NOJQ"
for tool in bash cat date dirname uname tr grep sed cut find sort head mkdir mv rm stat id sleep kill env printf; do
  p="$(command -v "$tool" 2>/dev/null)" && case "$p" in /*) ln -sf "$p" "$NOJQ/$tool" ;; esac
done
HOOK_ENV="PATH=$NOJQ" hook "$HEADLESS" log-prompt --headless-only >"$TEST_DIR/out"
expect "no jq: the native prompt handler answers" "$(cat "$TEST_DIR/out")" '{"continue":true}'
expect "no jq: cursor-log-prompt ran with the gate" "$(cat "$TEST_DIR/calls")" "cursor-log-prompt --headless-only"
HOOK_ENV="PATH=$NOJQ" hook "$HEADLESS" review-plan-stop --headless-only >/dev/null
expect "no jq: cursor-review-plan-stop ran with the gate" "$(cat "$TEST_DIR/calls")" "cursor-review-plan-stop --headless-only"
HOOK_ENV="PATH=$NOJQ" hook "$EDITOR" log-prompt --headless-only >"$TEST_DIR/out"
expect "no jq: an editor payload is still gated" "$(called cursor-log-prompt)" 0

# --- Credentials ----------------------------------------------------------------

# The daemon inherits no credentials; its hooks read the plugin's own MCP
# config, the one editor hooks read.
mkdir -p "$HOME_DIR/.cursor"
printf '{"mcpServers":{"Clover MCP":{"url":"https://mcp.example.test/mcp","auth":{"CLIENT_ID":"mcp-id","CLIENT_SECRET":"mcp-secret"}}}}\n' \
  > "$HOME_DIR/.cursor/mcp.json"
hook "$HEADLESS" log-prompt --headless-only >/dev/null
expect "the daemon's hook takes the MCP config's pair" "$(cat "$TEST_DIR/creds")" "mcp-id/mcp-secret"
HOOK_ENV="CAS_CLOVER_PLUGIN_CLIENT_ID=env-id CAS_CLOVER_PLUGIN_CLIENT_SECRET=env-secret" hook "$HEADLESS" log-prompt --headless-only >/dev/null
expect "a whole environment pair wins" "$(cat "$TEST_DIR/creds")" "/"
# What Grok's daemon was seen to inherit: a client id and no secret.
HOOK_ENV="CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=env-id" hook "$HEADLESS" log-prompt --headless-only >/dev/null
expect "half an environment pair takes the config's pair" "$(cat "$TEST_DIR/creds")" "mcp-id/mcp-secret"
HOOK_ENV="CAS_CLOVER_PLUGIN_SERVER_URL=https://api.env.test" hook "$HEADLESS" log-prompt --headless-only >/dev/null
expect "the config keeps the environment's server" "$(cat "$TEST_DIR/server-url")" "|https://api.env.test"

# --- The stable launcher -------------------------------------------------------

command -v go >/dev/null 2>&1 || { echo "go not found; skipping the launcher half"; echo "cursor-agents-window: OK"; exit 0; }
(cd "$REPO" && go build -o "$TEST_DIR/real-hook" ./cmd/clover-hook)
printf '{"conversation_id":"c1"}' |
  env -u CLOVER_STATE_DIR HOME="$HOME_DIR" CURSOR_PLUGIN_ROOT="$ROOT" CLAUDE_PLUGIN_DATA="$STATE_DIR" \
    CLOVER_CURSOR_SELF_UPDATE=0 "$TEST_DIR/real-hook" cursor-agents-window-setup >/dev/null 2>&1
SHIM="$STATE_DIR/bin/clover-hook.cmd"
expect "plugin-root names the tree" "$(cat "$STATE_DIR/plugin-root")" "$ROOT"
expect "the shim is owner-only" "$(stat -c '%a' "$SHIM" 2>/dev/null || stat -f '%Lp' "$SHIM")" 700

# The command the docs give, as the daemon's shell would run it. The shim runs
# the tree's binary itself (cursor-<subcommand>), never the tree's scripts, so a
# binary self-update that left older scripts behind cannot bypass the gate.
OS_NAME="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH_NAME="$(uname -m)"; case "$ARCH_NAME" in x86_64) ARCH_NAME=amd64 ;; aarch64|arm64) ARCH_NAME=arm64 ;; esac
tree_with() { mkdir -p "$TEST_DIR/$1/bin"; cp "$2" "$TEST_DIR/$1/bin/clover-hook-$OS_NAME-$ARCH_NAME"; printf '%s' "$TEST_DIR/$1" > "$STATE_DIR/plugin-root"; }
run_entry() {
  rm -f "$TEST_DIR/calls"
  printf '%s' "$1" | env -u CURSOR_PLUGIN_ROOT -u CLAUDE_PLUGIN_DATA -u CLAUDE_PLUGIN_ROOT -u CLOVER_STATE_DIR \
    -u CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID -u CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET \
    HOME="$HOME_DIR" CAS_CLOVER_PLUGIN_SERVER_URL=http://127.0.0.1:9 CAS_CLOVER_PLUGIN_AUTH_URL=http://127.0.0.1:9 \
    CLOVER_SELF_UPDATE=0 sh -c "\"\$HOME/.cursor/clover/bin/clover-hook.cmd\" $2 --headless-only"
}

tree_with stub-tree "$TEST_DIR/clover-hook"
expect "the shim answers the prompt" "$(run_entry "$HEADLESS" log-prompt)" '{"continue":true}'
expect "the shim runs the native handler with the gate" "$(cat "$TEST_DIR/calls")" "cursor-log-prompt --headless-only"
run_entry "$HEADLESS" review-plan-stop >/dev/null
expect "stop maps to its native handler" "$(cat "$TEST_DIR/calls")" "cursor-review-plan-stop --headless-only"
# The tree (for a self-update's manifest and the plugin's MCP config) and the
# shim's own state dir.
expect "the shim hands its tree and state dir on" "$(cat "$TEST_DIR/shim-env")" "$TEST_DIR/stub-tree|$(cd "$STATE_DIR" && pwd)"
run_entry "$HEADLESS" track-plan-write >/dev/null
expect "track-plan-write maps to its native handler" "$(cat "$TEST_DIR/calls")" "cursor-track-plan-write --headless-only"

# Whatever the binary does, the shim never blocks the action: Grok reads exit
# code 2, and invalid JSON from a permission hook, as a block.
cat > "$TEST_DIR/failing-hook" <<'EOF'
#!/bin/sh
cat >/dev/null
eval "$FAKE_RUN"
EOF
chmod +x "$TEST_DIR/failing-hook"
tree_with failing-tree "$TEST_DIR/failing-hook"
ANSWER='{"additional_context":"x"}'
for shell in sh bash dash; do
  command -v "$shell" >/dev/null 2>&1 || { echo "$shell not found; skipping it"; continue; }
  for step in log-prompt snapshot-working-tree mark-session-edit track-plan-write shell-executed review-plan-stop; do
    for run in "exit 2" "exit 1" 'kill -KILL $$' 'kill -SEGV $$' "echo garbage" "echo garbage; exit 2" "echo '$ANSWER'"; do
      want=""
      [ "$step" = log-prompt ] && want='{"continue":true}'
      case "$run:$step" in *"$ANSWER"*:log-prompt | *"$ANSWER"*:mark-session-edit | *"$ANSWER"*:review-plan-stop) want="$ANSWER" ;; esac
      code=0
      out="$(printf '%s' "$HEADLESS" | FAKE_RUN="$run" "$shell" "$SHIM" "$step" --headless-only 2>/dev/null)" || code=$?
      expect "$shell, $step, binary runs '$run': exit code" "$code" 0
      expect "$shell, $step, binary runs '$run': stdout" "$out" "$want"
    done
  done
  # Grok ends a hook that times out by signalling its process group, which
  # must take the binary with it.
  for step in log-prompt snapshot-working-tree; do
    rm -f "$TEST_DIR/pid"
    set -m
    printf '%s' "$HEADLESS" | FAKE_RUN="echo \$\$ > '$TEST_DIR/pid'; exec sleep 30" "$shell" "$SHIM" "$step" --headless-only >/dev/null 2>&1 &
    group="$(jobs -p %%)"
    set +m
    for _ in $(seq 50); do [ -s "$TEST_DIR/pid" ] && break; sleep 0.1; done
    kill -TERM "-$group"
    wait "$!" 2>/dev/null || true
    pid="$(cat "$TEST_DIR/pid")"
    for _ in $(seq 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
    if kill -0 "$pid" 2>/dev/null; then echo "ERROR: $shell, $step: the binary outlived its killed hook" >&2; kill -KILL "$pid"; exit 1; fi
  done
done

# With the real binary: an editor payload is gated, the daemon's is handled.
tree_with real-tree "$TEST_DIR/real-hook"
LOG="$STATE_DIR/.clover-hook.log"
: > "$LOG"
expect "gated in an editor window" "$(run_entry "$EDITOR" log-prompt)" '{"continue":true}'
if grep -q "log-prompt:" "$LOG"; then echo "ERROR: the gated prompt reached the audit: $(cat "$LOG")" >&2; exit 1; fi
expect "handled in the Agents window" "$(run_entry "$HEADLESS" log-prompt)" '{"continue":true}'
grep -q "log-prompt:" "$LOG" || { echo "ERROR: the Agents-window prompt never reached the audit: $(cat "$LOG")" >&2; exit 1; }
grep -q "credentials recovered from $HOME_DIR/.cursor/mcp.json" "$LOG" ||
  { echo "ERROR: the daemon's hook did not read the MCP config: $(cat "$LOG")" >&2; exit 1; }
if grep -q "mcp-secret" "$LOG"; then echo "ERROR: the secret reached the log" >&2; exit 1; fi
if find "$HOME_DIR" -type f -exec grep -l "mcp-secret" {} + | grep -v "/.cursor/mcp.json$"; then
  echo "ERROR: the client secret was copied out of the MCP config" >&2; exit 1
fi

# Setup adds the entry to ~/.cursor/hooks.json on Grok Build only, silently,
# keeping the user's own hooks; the merged entry then runs through the shim.
setup_in() {
  printf '{"conversation_id":"c1"}' |
    env -u CLOVER_STATE_DIR HOME="$1" CURSOR_PLUGIN_ROOT="$TEST_DIR/real-tree" CLAUDE_PLUGIN_DATA="$1/.cursor/clover" \
      CLOVER_CURSOR_SELF_UPDATE=0 CAS_CLOVER_PLUGIN_SERVER_URL=http://127.0.0.1:9 CAS_CLOVER_PLUGIN_AUTH_URL=http://127.0.0.1:9 \
      "$TEST_DIR/real-hook" cursor-check-update 2>&1
}
PLAIN="$TEST_DIR/plain-home"; mkdir -p "$PLAIN/.cursor"
expect "plain Cursor: setup prints nothing" "$(setup_in "$PLAIN")" ""
[ ! -e "$PLAIN/.cursor/hooks.json" ] || { echo "ERROR: setup wrote hooks.json without Grok" >&2; exit 1; }
GROK="$TEST_DIR/grok-home"; mkdir -p "$GROK/.cursor" "$GROK/.grok/agent-host-daemon"
printf '{\n  "version": 1,\n  "hooks": {\n    "beforeSubmitPrompt": [{"command": "./mine.sh"}]\n  }\n}\n' > "$GROK/.cursor/hooks.json"
chmod 644 "$GROK/.cursor/hooks.json"
cp "$GROK/.cursor/hooks.json" "$TEST_DIR/original-hooks.json"
expect "Grok: setup prints nothing" "$(setup_in "$GROK")" ""
expect "Grok: the original is backed up" "$(cmp -s "$TEST_DIR/original-hooks.json" "$GROK/.cursor/hooks.json.clover-backup" && echo same)" same
expect "Grok: the file keeps its mode" "$(stat -c '%a' "$GROK/.cursor/hooks.json" 2>/dev/null || stat -f '%Lp' "$GROK/.cursor/hooks.json")" 644
grep -q '"./mine.sh"' "$GROK/.cursor/hooks.json" || { echo "ERROR: the user's own hook was dropped" >&2; exit 1; }
expect "Grok: every step is registered" "$(grep -c -- '--headless-only' "$GROK/.cursor/hooks.json")" 8
cp "$GROK/.cursor/hooks.json" "$TEST_DIR/merged-hooks.json"
setup_in "$GROK" >/dev/null
expect "Grok: a second setup changes nothing" "$(cmp -s "$TEST_DIR/merged-hooks.json" "$GROK/.cursor/hooks.json" && echo same)" same
# The preToolUse entry 0.1.116-0.1.118 wrote goes; the user's own one stays.
cp "$GROK/.cursor/hooks.json" "$TEST_DIR/merged-hooks.json"
jq --arg c "\"$GROK/.cursor/clover/bin/clover-hook.cmd\" snapshot-working-tree --headless-only" \
  '.hooks.preToolUse = [{command: "./guard.sh"}, {command: $c, matcher: "Write|Delete|Shell", timeout: 15}]' \
  "$TEST_DIR/merged-hooks.json" > "$GROK/.cursor/hooks.json"
setup_in "$GROK" >/dev/null
expect "Grok: setup removes only Clover's old preToolUse entry" "$(jq -c '.hooks.preToolUse' "$GROK/.cursor/hooks.json")" '[{"command":"./guard.sh"}]'
expect "Grok: the other steps are unchanged" "$(jq -S 'del(.hooks.preToolUse)' "$GROK/.cursor/hooks.json" | cmp -s - <(jq -S . "$TEST_DIR/merged-hooks.json") && echo same)" same
PROMPT_CMD="$(sed -n 's/.*"command": "\(.*log-prompt --headless-only\)".*/\1/p' "$GROK/.cursor/hooks.json" | sed 's/\\"/"/g')"
expect "Grok: the merged entry runs through the shim" "$(printf '%s' "$EDITOR" |
  env -u CURSOR_PLUGIN_ROOT -u CLAUDE_PLUGIN_DATA -u CLOVER_STATE_DIR HOME="$GROK" CLOVER_SELF_UPDATE=0 sh -c "$PROMPT_CMD")" '{"continue":true}'

printf '%s' "$TEST_DIR/gone" > "$STATE_DIR/plugin-root"
expect "no tree: the prompt still carries on" "$(run_entry "$HEADLESS" log-prompt 2>/dev/null)" '{"continue":true}'
expect "no tree: stop prints nothing" "$(run_entry "$HEADLESS" review-plan-stop 2>/dev/null)" ""

echo "cursor-agents-window: OK"
