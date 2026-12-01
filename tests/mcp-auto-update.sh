#!/usr/bin/env bash
# The MCP plugins (clover-for-security-teams, clover-for-developers) update
# themselves at session start through scripts/check-update.sh. CLOVER_SELF_UPDATE
# turns that off, as it does for every other Clover plugin. This runs each
# plugin's script, for Claude Code and Codex, with stubbed curl and agent CLIs:
# with the switch off nothing is fetched or run, and with it on an update is
# applied.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

FAILED=0
fail() { echo "FAIL: $*" >&2; FAILED=1; }

TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT
STUBS="$TEST_DIR/stubs"
mkdir -p "$STUBS"
CALLS="$TEST_DIR/calls.log"

# curl serves a marketplace naming 9.9.9 for both plugins; claude and codex log
# what they were asked to do.
cat > "$STUBS/curl" <<'EOF'
#!/bin/sh
echo curl >> "$CALLS"
printf '{"plugins":[{"name":"clover-for-security-teams","version":"9.9.9"},{"name":"clover-for-developers","version":"9.9.9"}]}'
EOF
for cli in claude codex; do
  printf '#!/bin/sh\necho "%s $*" >> "$CALLS"\n' "$cli" > "$STUBS/$cli"
done
chmod +x "$STUBS"/*

# run_check <plugin> <agent> <CLOVER_SELF_UPDATE> <agent's own switch> — one
# session start of a plugin at version 0.0.1, with a fresh throttle stamp so
# the check is due.
run_check() {
  local plugin="$1" agent="$2" root
  root="$(mktemp -d "$TEST_DIR/run.XXXXXX")"
  mkdir -p "$root/.claude-plugin" "$root/.codex-plugin" "$root/data"
  printf '{"name":"%s","version":"0.0.1"}\n' "$plugin" | tee "$root/.claude-plugin/plugin.json" > "$root/.codex-plugin/plugin.json"
  : > "$CALLS"
  env PATH="$STUBS:$PATH" CALLS="$CALLS" CLOVER_SELF_UPDATE="$3" \
    CLOVER_CLAUDE_SELF_UPDATE="" CLOVER_CODEX_SELF_UPDATE="" "$own_switch=$4" \
    CLAUDE_PLUGIN_ROOT="$root" CLAUDE_PLUGIN_DATA="$root/data" HOME="$TEST_DIR/home" \
    bash "$plugin/scripts/check-update.sh" "$agent" 2>/dev/null
}

# updated / not_updated <what> — whether the last run applied the update.
updated() {
  grep -qxF "$update_call" "$CALLS" || fail "$1 never applied the update: $(tr '\n' ';' < "$CALLS")"
}
not_updated() {
  [ ! -s "$CALLS" ] || fail "$1 still ran: $(tr '\n' ';' < "$CALLS")"
}

for plugin in clover-for-security-teams clover-for-developers; do
  for agent in claude codex; do
    case "$agent" in
      claude) own_switch=CLOVER_CLAUDE_SELF_UPDATE update_call="claude plugin update $plugin@clover-security" ;;
      codex) own_switch=CLOVER_CODEX_SELF_UPDATE update_call="codex plugin add $plugin@clover-security" ;;
    esac
    for off in 0 false off no OFF; do
      run_check "$plugin" "$agent" "$off" ""
      not_updated "$plugin ($agent) with CLOVER_SELF_UPDATE=$off"
      run_check "$plugin" "$agent" "" "$off"
      not_updated "$plugin ($agent) with $own_switch=$off"
    done
    run_check "$plugin" "$agent" "" ""
    updated "$plugin ($agent) with updates on"
    # The agent's own switch wins over the shared one, either way.
    run_check "$plugin" "$agent" 0 1
    updated "$plugin ($agent) with CLOVER_SELF_UPDATE=0 and $own_switch=1"
    run_check "$plugin" "$agent" 1 0
    not_updated "$plugin ($agent) with CLOVER_SELF_UPDATE=1 and $own_switch=0"
  done
done

if [ "$FAILED" != 0 ]; then
  exit 1
fi
echo "mcp-auto-update.sh: ok"
