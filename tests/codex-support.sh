#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT

bash -n "$ROOT/codex/scripts/install.sh" "$ROOT/codex/scripts/run-hook.sh" "$ROOT/codex/managed/run-hook.sh"
# The OpenAI plugin directory requires these listing URLs, each HTTPS and at
# most 1024 characters, under each Codex manifest's interface.
python3 - "$ROOT/.codex-plugin/plugin.json" \
  "$ROOT/clover-for-security-teams/.codex-plugin/plugin.json" \
  "$ROOT/clover-for-developers/.codex-plugin/plugin.json" <<'PY'
import json, pathlib, sys
for manifest in sys.argv[1:]:
    interface = json.loads(pathlib.Path(manifest).read_text())["interface"]
    for key in ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"):
        url = interface.get(key) or ""
        assert url.startswith("https://") and len(url) <= 1024, (manifest, key, url)
PY
python3 - "$ROOT/codex/hooks/hooks.json" <<'PY'
import json, pathlib, sys
hooks = json.loads(pathlib.Path(sys.argv[1]).read_text())["hooks"]
session_start = hooks["SessionStart"][0]["hooks"]
assert len(session_start) == 2, session_start
assert session_start[0]["command"].endswith("codex-check-update"), session_start
assert session_start[0]["async"] is True, session_start
# The session baseline must be pinned before the first turn, so it runs sync.
assert session_start[1]["command"].endswith("codex-session-start"), session_start
assert "async" not in session_start[1] and session_start[1]["timeout"] <= 30, session_start
# The working-tree snapshot is what tells PostToolUse whether the patch or
# command edited, so it runs sync before each.
pre_tool_use = hooks["PreToolUse"]
assert [group["matcher"] for group in pre_tool_use] == ["apply_patch", "apply_patch|Bash"], pre_tool_use
assert pre_tool_use[1]["hooks"][0]["command"].endswith("codex-snapshot-working-tree"), pre_tool_use
assert "async" not in pre_tool_use[1]["hooks"][0] and pre_tool_use[1]["hooks"][0]["timeout"] == 15, pre_tool_use
post_tool_use = hooks["PostToolUse"]
assert [group["matcher"] for group in post_tool_use] == ["apply_patch", "Bash"], post_tool_use
assert all(len(group["hooks"]) == 1 and group["hooks"][0]["command"].endswith("codex-log-edited-files") for group in post_tool_use), post_tool_use
# PostToolUse injects finished implementation reviews, so it runs sync; the
# Bash entry fires for every shell command and never polls, so it is shorter.
assert "async" not in post_tool_use[0]["hooks"][0] and post_tool_use[0]["hooks"][0]["timeout"] == 20, post_tool_use
assert "async" not in post_tool_use[1]["hooks"][0] and post_tool_use[1]["hooks"][0]["timeout"] == 10, post_tool_use
stop = hooks["Stop"][0]["hooks"]
assert len(stop) == 2, stop
assert stop[0]["command"].endswith("codex-review-plan") and "async" not in stop[0], stop
assert stop[1]["command"].endswith("codex-stop-implementation-review"), stop
assert stop[1]["async"] is True and stop[1]["timeout"] == 30, stop
user_prompt = hooks["UserPromptSubmit"][0]["hooks"]
assert len(user_prompt) == 2, user_prompt
assert user_prompt[0]["command"].endswith("codex-inject-implementation-requirements"), user_prompt
assert "async" not in user_prompt[0] and user_prompt[0]["timeout"] == 10, user_prompt
assert user_prompt[1]["command"].endswith("codex-log-prompt") and user_prompt[1]["async"] is True, user_prompt
PY

FAKE_MARKETPLACE="$TEST_DIR/marketplace"
mkdir -p "$FAKE_MARKETPLACE/.codex-plugin" "$FAKE_MARKETPLACE/.claude-plugin" \
  "$FAKE_MARKETPLACE/bin" "$FAKE_MARKETPLACE/codex/managed"
cp "$ROOT/.codex-plugin/plugin.json" "$FAKE_MARKETPLACE/.codex-plugin/plugin.json"
cp "$ROOT/.claude-plugin/plugin.json" "$FAKE_MARKETPLACE/.claude-plugin/plugin.json"
cp "$ROOT/codex/managed/run-hook.sh" "$FAKE_MARKETPLACE/codex/managed/run-hook.sh"
cp "$ROOT/codex/managed/requirements.toml.template" "$FAKE_MARKETPLACE/codex/managed/requirements.toml.template"

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$OS" in darwin*) OS=darwin ;; linux*) OS=linux ;; esac
ARCH="$(uname -m)"
case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; esac
BINARY_NAME="clover-hook-${OS}-${ARCH}"
cat > "$FAKE_MARKETPLACE/bin/$BINARY_NAME" <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = codex-doctor ]; then
  sed -n '1p' >/dev/null
  printf '%s\n' '{"ok":true,"stage":"complete"}'
  exit 0
fi
printf 'fake clover hook: %s\n' "$*" >&2
EOF
chmod +x "$FAKE_MARKETPLACE/bin/$BINARY_NAME"
(
  cd "$FAKE_MARKETPLACE/bin"
  if command -v sha256sum >/dev/null; then
    sha256sum "$BINARY_NAME" > checksums.sha256
  else
    shasum -a 256 "$BINARY_NAME" > checksums.sha256
  fi
)

MOCK_BIN="$TEST_DIR/mock-bin"
mkdir -p "$MOCK_BIN"
cat > "$MOCK_BIN/codex" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CODEX_COMMAND_LOG"
EOF
chmod +x "$MOCK_BIN/codex"

cp "$ROOT/codex/scripts/install.sh" "$TEST_DIR/install.sh"
chmod +x "$TEST_DIR/install.sh"

COMMON_ENV=(
  "PATH=$MOCK_BIN:$PATH"
  "HOME=$TEST_DIR/home"
  "CLOVER_MARKETPLACE_URL=file://$FAKE_MARKETPLACE"
  "CLOVER_MARKETPLACE_GIT_URL=https://example.invalid/clover.git"
  "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=test-client"
  "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=test-secret"
  "CAS_CLOVER_PLUGIN_CLIENT_ID=legacy-client"
  "CAS_CLOVER_PLUGIN_CLIENT_SECRET=legacy-secret"
  "CLOVER_NO_PROMPT=1"
)
mkdir -p "$TEST_DIR/home"

# Developer mode: marketplace + plugin registration, verified binary,
# protected credentials, and a real doctor invocation all happen in one run.
CODEX_HOME="$TEST_DIR/codex-home"
CODEX_COMMAND_LOG="$TEST_DIR/codex-commands.log"
env "${COMMON_ENV[@]}" CODEX_HOME="$CODEX_HOME" CODEX_COMMAND_LOG="$CODEX_COMMAND_LOG" \
  bash "$TEST_DIR/install.sh" > "$TEST_DIR/developer.out"
grep -q 'plugin marketplace add https://example.invalid/clover.git' "$CODEX_COMMAND_LOG"
grep -q 'plugin marketplace upgrade clover-security' "$CODEX_COMMAND_LOG"
grep -q 'plugin add clover@clover-security' "$CODEX_COMMAND_LOG"
grep -q 'backend verification succeeded' "$TEST_DIR/developer.out"
test -x "$CODEX_HOME/plugins/data/clover-clover-security/bin/clover-hook"
python3 - "$CODEX_HOME/plugins/data/clover-clover-security/env.sh" <<'PY'
import os, stat, sys
path = sys.argv[1]
mode = stat.S_IMODE(os.stat(path).st_mode)
assert mode == 0o600, oct(mode)
content = open(path).read()
for name in (
    "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID",
    "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET",
    "CAS_CLOVER_PLUGIN_CLIENT_ID",
    "CAS_CLOVER_PLUGIN_CLIENT_SECRET",
):
    assert "export " + name + "=" in content, (name, content)
assert "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=test-client" in content
assert "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=test-secret" in content
assert "CAS_CLOVER_PLUGIN_CLIENT_ID=test-client" in content
assert "CAS_CLOVER_PLUGIN_CLIENT_SECRET=test-secret" in content
PY

# Binary-mode checksum manifests prefix the filename with `*`; the installer
# must accept both that standard format and the text-mode format above.
CHECKSUM="$(awk '{ print $1; exit }' "$FAKE_MARKETPLACE/bin/checksums.sha256")"
printf '%s *%s\n' "$CHECKSUM" "$BINARY_NAME" > "$FAKE_MARKETPLACE/bin/checksums.sha256"

# Beta mode must keep the same one-command install experience while selecting
# the beta marketplace identity. URL overrides keep this test offline.
BETA_CODEX_HOME="$TEST_DIR/beta-codex-home"
BETA_COMMAND_LOG="$TEST_DIR/beta-codex-commands.log"
env "${COMMON_ENV[@]}" CODEX_HOME="$BETA_CODEX_HOME" CODEX_COMMAND_LOG="$BETA_COMMAND_LOG" \
  bash "$TEST_DIR/install.sh" --beta > "$TEST_DIR/beta.out"
grep -q 'plugin marketplace add https://example.invalid/clover.git' "$BETA_COMMAND_LOG"
grep -q 'plugin add clover@clover-security-beta' "$BETA_COMMAND_LOG"
grep -q 'backend verification succeeded' "$TEST_DIR/beta.out"
test -x "$BETA_CODEX_HOME/plugins/data/clover-clover-security-beta/bin/clover-hook"
test -f "$BETA_CODEX_HOME/plugins/data/clover-clover-security-beta/env.sh"
test ! -e "$BETA_CODEX_HOME/plugins/data/clover-clover-security"

# The dispatcher must never guess between public and beta state directories.
# Codex supplies CLAUDE_PLUGIN_DATA; without it the safe behavior is fail-open.
mkdir -p "$BETA_CODEX_HOME/plugins/data/clover-clover-security/bin"
cp "$FAKE_MARKETPLACE/bin/$BINARY_NAME" "$BETA_CODEX_HOME/plugins/data/clover-clover-security/bin/clover-hook"
DISPATCHER_OUTPUT="$(env -u CLAUDE_PLUGIN_DATA \
  HOME="$TEST_DIR/home" CODEX_HOME="$BETA_CODEX_HOME" CLAUDE_PLUGIN_ROOT="$ROOT" \
  bash "$ROOT/codex/scripts/run-hook.sh" codex-doctor 2>&1)"
case "$DISPATCHER_OUTPUT" in
  *'fail-open (plugin data directory missing)'*) ;;
  *) printf 'dispatcher guessed a Clover data directory: %s\n' "$DISPATCHER_OUTPUT" >&2; exit 1 ;;
esac

# SessionStart must remember which plugin-cache version it bootstrapped from.
# A compatible binary self-update changes .version; a later SessionStart from
# the same cache must preserve that newer binary instead of restoring the
# bundled one and racing the Stop hook.
DEVELOPER_DATA="$CODEX_HOME/plugins/data/clover-clover-security"
CLAUDE_PLUGIN_ROOT="$ROOT" CLAUDE_PLUGIN_DATA="$DEVELOPER_DATA" \
  bash "$ROOT/codex/scripts/setup.sh"
test -s "$DEVELOPER_DATA/bin/.codex-source-version"
printf '%s\n' '#!/usr/bin/env bash' 'printf self-updated' > "$DEVELOPER_DATA/bin/clover-hook"
chmod +x "$DEVELOPER_DATA/bin/clover-hook"
printf '%s\n' '9.9.9' > "$DEVELOPER_DATA/bin/.version"
CLAUDE_PLUGIN_ROOT="$ROOT" CLAUDE_PLUGIN_DATA="$DEVELOPER_DATA" \
  bash "$ROOT/codex/scripts/setup.sh"
test "$("$DEVELOPER_DATA/bin/clover-hook")" = 'self-updated'
test "$(cat "$DEVELOPER_DATA/bin/.version")" = '9.9.9'

# An incomplete file from an earlier/manual setup must never be treated as
# configured. Otherwise a cached token can make doctor pass until that token
# expires, leaving the next session unable to authenticate.
INCOMPLETE_HOME="$TEST_DIR/incomplete-codex-home"
INCOMPLETE_DATA="$INCOMPLETE_HOME/plugins/data/clover-clover-security"
mkdir -p "$INCOMPLETE_DATA"
printf '%s\n' 'export CLOVER_CODEX_SELF_UPDATE=0' > "$INCOMPLETE_DATA/env.sh"
if env \
  "PATH=$MOCK_BIN:$PATH" \
  "HOME=$TEST_DIR/home" \
  "CLOVER_MARKETPLACE_URL=file://$FAKE_MARKETPLACE" \
  "CLOVER_MARKETPLACE_GIT_URL=https://example.invalid/clover.git" \
  "CLOVER_NO_PROMPT=1" \
  CODEX_HOME="$INCOMPLETE_HOME" \
  CODEX_COMMAND_LOG="$TEST_DIR/incomplete-codex-commands.log" \
  bash "$TEST_DIR/install.sh" > "$TEST_DIR/incomplete.out" 2>&1; then
  printf 'developer installer accepted an incomplete credential file\n' >&2
  exit 1
fi
grep -q 'client credentials are required' "$TEST_DIR/incomplete.out"

# Managed mode: render absolute hook commands, install the runtime without a
# plugin source, and keep broad allow_managed_hooks_only policy unset.
SYSTEM_DIR="$TEST_DIR/opt/clover/codex"
REQUIREMENTS_FILE="$TEST_DIR/etc/codex/requirements.toml"
MANAGED_DATA="$TEST_DIR/managed-data"
env "${COMMON_ENV[@]}" \
  CLOVER_CODEX_SYSTEM_DIR="$SYSTEM_DIR" \
  CLOVER_CODEX_REQUIREMENTS_FILE="$REQUIREMENTS_FILE" \
  CLOVER_CODEX_DATA_DIR="$MANAGED_DATA" \
  CLOVER_CODEX_NO_SUDO=1 \
  bash "$TEST_DIR/install.sh" --managed > "$TEST_DIR/managed.out"
grep -q 'backend verification succeeded' "$TEST_DIR/managed.out"
test -x "$SYSTEM_DIR/run-hook.sh"
test -x "$SYSTEM_DIR/bin/clover-hook"
python3 - "$REQUIREMENTS_FILE" "$SYSTEM_DIR" <<'PY'
import pathlib, sys, tomllib
path, managed_dir = pathlib.Path(sys.argv[1]), sys.argv[2]
config = tomllib.loads(path.read_text())
assert config["features"]["hooks"] is True
assert config["hooks"]["managed_dir"] == managed_dir
assert "allow_managed_hooks_only" not in config
assert set(config["hooks"]) == {"managed_dir", "SessionStart", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit"}
commands = [hook["command"] for event in ("SessionStart", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit") for group in config["hooks"][event] for hook in group["hooks"]]
assert [group["matcher"] for group in config["hooks"]["PreToolUse"]] == ["^apply_patch$", "^(apply_patch|Bash)$"], config["hooks"]["PreToolUse"]
assert commands.count(managed_dir + "/run-hook.sh codex-snapshot-working-tree") == 1, commands
shell_pre_tool_use_hook = config["hooks"]["PreToolUse"][1]["hooks"][0]
assert "async" not in shell_pre_tool_use_hook and shell_pre_tool_use_hook["timeout"] == 15, shell_pre_tool_use_hook
assert [group["matcher"] for group in config["hooks"]["PostToolUse"]] == ["^apply_patch$", "^Bash$"], config["hooks"]["PostToolUse"]
assert commands.count(managed_dir + "/run-hook.sh codex-log-edited-files") == 2, commands
assert commands.count(managed_dir + "/run-hook.sh codex-session-start") == 1, commands
assert "async" not in config["hooks"]["SessionStart"][0]["hooks"][0], config["hooks"]["SessionStart"]
assert all(command.startswith(managed_dir + "/run-hook.sh ") for command in commands), commands
post_tool_use_hook = config["hooks"]["PostToolUse"][0]["hooks"][0]
assert "async" not in post_tool_use_hook and post_tool_use_hook["timeout"] == 20, post_tool_use_hook
shell_post_tool_use_hook = config["hooks"]["PostToolUse"][1]["hooks"][0]
assert "async" not in shell_post_tool_use_hook and shell_post_tool_use_hook["timeout"] == 10, shell_post_tool_use_hook
stop = config["hooks"]["Stop"][0]["hooks"]
assert [hook["command"] for hook in stop] == [managed_dir + "/run-hook.sh codex-review-plan", managed_dir + "/run-hook.sh codex-stop-implementation-review"], stop
assert "async" not in stop[0] and stop[1]["async"] is True and stop[1]["timeout"] == 30, stop
user_prompt = config["hooks"]["UserPromptSubmit"][0]["hooks"]
assert [hook["command"] for hook in user_prompt] == [managed_dir + "/run-hook.sh codex-inject-implementation-requirements", managed_dir + "/run-hook.sh codex-log-prompt"], user_prompt
assert "async" not in user_prompt[0] and user_prompt[0]["timeout"] == 10 and user_prompt[1]["async"] is True, user_prompt
PY

# An organization-owned requirements file is never replaced or appended to by
# the one-liner; the administrator must merge the shipped template centrally.
FOREIGN_REQUIREMENTS="$TEST_DIR/foreign/requirements.toml"
mkdir -p "$(dirname "$FOREIGN_REQUIREMENTS")"
printf '%s\n' 'allowed_sandbox_modes = ["read-only"]' > "$FOREIGN_REQUIREMENTS"
if env "${COMMON_ENV[@]}" \
  CLOVER_CODEX_SYSTEM_DIR="$TEST_DIR/foreign-system" \
  CLOVER_CODEX_REQUIREMENTS_FILE="$FOREIGN_REQUIREMENTS" \
  CLOVER_CODEX_DATA_DIR="$MANAGED_DATA" \
  CLOVER_CODEX_NO_SUDO=1 \
  bash "$TEST_DIR/install.sh" --managed > "$TEST_DIR/foreign.out" 2>&1; then
  printf 'managed installer overwrote an organization requirements file\n' >&2
  exit 1
fi
test "$(cat "$FOREIGN_REQUIREMENTS")" = 'allowed_sandbox_modes = ["read-only"]'

# Codex lists the MCP plugins from .claude-plugin/marketplace.json but, once
# installed, reads only each plugin's .codex-plugin/plugin.json: its
# mcpServers and hooks paths replace the marketplace entry's and the default
# hooks/hooks.json (verified on Codex CLI 0.167.0 with `codex mcp get` and the
# app-server's hooks/list). Codex interpolates nothing in a plugin's MCP URL —
# not ${user_config.*}, not ${VAR:-default} — so its config must be concrete,
# and its tool timeout defaults far below Clover's long streaming turns.
for plugin in clover-for-security-teams clover-for-developers; do
  MANIFEST="$ROOT/$plugin/.codex-plugin/plugin.json"
  for field in name:"$plugin" skills:./skills/ mcpServers:./codex-mcp.json hooks:./hooks/codex-hooks.json; do
    key="${field%%:*}"; want="${field#*:}"
    got="$(jq -r --arg k "$key" '.[$k] // ""' "$MANIFEST")"
    [ "$got" = "$want" ] || { printf '%s must set "%s": "%s" (got %s)\n' "$MANIFEST" "$key" "$want" "$got" >&2; exit 1; }
  done
  test "$(jq -r '.interface.displayName' "$MANIFEST")" = "$(jq -r '.displayName' "$ROOT/$plugin/.cursor-plugin/plugin.json")"

  SERVER="$(jq -r '.mcpServers | keys[0]' "$ROOT/$plugin/claude-mcp.json")"
  test "$(jq -r '.mcpServers | keys | join(",")' "$ROOT/$plugin/codex-mcp.json")" = "$SERVER"
  test "$(jq -r --arg s "$SERVER" '.mcpServers[$s].type' "$ROOT/$plugin/codex-mcp.json")" = http
  CLAUDE_URL="$(jq -r --arg s "$SERVER" '.mcpServers[$s].url' "$ROOT/$plugin/claude-mcp.json")"
  CODEX_URL="$(jq -r --arg s "$SERVER" '.mcpServers[$s].url' "$ROOT/$plugin/codex-mcp.json")"
  case "$CODEX_URL" in
    *'${'*|[!h]*) printf '%s/codex-mcp.json url must be a concrete https URL (got %s)\n' "$plugin" "$CODEX_URL" >&2; exit 1 ;;
  esac
  test "${CODEX_URL#https://*/}" = "${CLAUDE_URL#*\}/}"
  CLAUDE_TIMEOUT_SEC="$(jq -r --arg s "$SERVER" '(.mcpServers[$s].timeout // 0) / 1000 | floor' "$ROOT/$plugin/claude-mcp.json")"
  CODEX_TIMEOUT_SEC="$(jq -r --arg s "$SERVER" '.mcpServers[$s].tool_timeout_sec // 0' "$ROOT/$plugin/codex-mcp.json")"
  [ "$CODEX_TIMEOUT_SEC" -ge "$CLAUDE_TIMEOUT_SEC" ] \
    || { printf '%s tool_timeout_sec %s is below Claude'\''s %ss\n' "$plugin" "$CODEX_TIMEOUT_SEC" "$CLAUDE_TIMEOUT_SEC" >&2; exit 1; }
done

# The MCP plugins' SessionStart update runs under Codex with the `codex`
# argument: it must compare the Codex manifest's version (the one Codex
# installed), apply the update through the codex CLI, and never reach for the
# claude CLI. Without the argument it stays Claude Code's update path.
# The update switches must not leak in from the caller's environment; each
# case below sets its own.
unset CLOVER_SELF_UPDATE CLOVER_CLAUDE_SELF_UPDATE CLOVER_CODEX_SELF_UPDATE
UPDATE_BIN="$TEST_DIR/update-bin"
mkdir -p "$UPDATE_BIN"
cat > "$UPDATE_BIN/curl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "curl $*" >> "$AGENT_COMMAND_LOG"
printf '%s\n' '{"plugins":[{"name":"clover-for-security-teams","version":"9.9.9"},{"name":"clover-for-developers","version":"9.9.9"}]}'
EOF
for agent_cli in codex claude; do
  cat > "$UPDATE_BIN/$agent_cli" <<EOF
#!/usr/bin/env bash
printf '%s\n' "$agent_cli \$*" >> "\$AGENT_COMMAND_LOG"
EOF
done
chmod +x "$UPDATE_BIN"/*

for plugin in clover-for-security-teams clover-for-developers; do
  PLUGIN_COPY="$TEST_DIR/$plugin"
  cp -R "$ROOT/$plugin" "$PLUGIN_COPY"
  # Only the Codex manifest is behind: an update proves the script read it.
  jq '.version = "9.9.9"' "$ROOT/$plugin/.claude-plugin/plugin.json" > "$PLUGIN_COPY/.claude-plugin/plugin.json"
  jq '.version = "0.0.1"' "$ROOT/$plugin/.codex-plugin/plugin.json" > "$PLUGIN_COPY/.codex-plugin/plugin.json"

  COMMAND="$(jq -r '.hooks.SessionStart[0].hooks[0].command' "$PLUGIN_COPY/hooks/codex-hooks.json")"
  AGENT_COMMAND_LOG="$TEST_DIR/$plugin-codex-update.log"
  env PATH="$UPDATE_BIN:$PATH" HOME="$TEST_DIR/home" AGENT_COMMAND_LOG="$AGENT_COMMAND_LOG" \
    CLAUDE_PLUGIN_ROOT="$PLUGIN_COPY" CLAUDE_PLUGIN_DATA="$TEST_DIR/$plugin-codex-data" \
    bash -c "$COMMAND" 2> "$TEST_DIR/$plugin-codex-update.err"
  grep -qx 'codex plugin marketplace upgrade clover-security' "$AGENT_COMMAND_LOG"
  grep -qx "codex plugin add $plugin@clover-security" "$AGENT_COMMAND_LOG"
  if grep -q '^claude ' "$AGENT_COMMAND_LOG"; then
    printf '%s Codex update reached the claude CLI\n' "$plugin" >&2
    exit 1
  fi
  grep -q "updated 0.0.1 -> 9.9.9" "$TEST_DIR/$plugin-codex-update.err"

  # Claude Code's path reads its own manifest, which is already current here.
  AGENT_COMMAND_LOG="$TEST_DIR/$plugin-claude-current.log"
  env PATH="$UPDATE_BIN:$PATH" HOME="$TEST_DIR/home" AGENT_COMMAND_LOG="$AGENT_COMMAND_LOG" \
    CLAUDE_PLUGIN_ROOT="$PLUGIN_COPY" CLAUDE_PLUGIN_DATA="$TEST_DIR/$plugin-claude-current-data" \
    bash "$PLUGIN_COPY/scripts/check-update.sh"
  if grep -q '^claude \|^codex ' "$AGENT_COMMAND_LOG"; then
    printf '%s Claude update ran with a current Claude manifest: %s\n' "$plugin" "$(cat "$AGENT_COMMAND_LOG")" >&2
    exit 1
  fi

  # Swap which manifest is behind: Claude Code's path must now update through
  # the claude CLI alone.
  jq '.version = "0.0.1"' "$ROOT/$plugin/.claude-plugin/plugin.json" > "$PLUGIN_COPY/.claude-plugin/plugin.json"
  jq '.version = "9.9.9"' "$ROOT/$plugin/.codex-plugin/plugin.json" > "$PLUGIN_COPY/.codex-plugin/plugin.json"
  COMMAND="$(jq -r '.hooks.SessionStart[0].hooks[0].command' "$PLUGIN_COPY/hooks/hooks.json")"
  AGENT_COMMAND_LOG="$TEST_DIR/$plugin-claude-update.log"
  env PATH="$UPDATE_BIN:$PATH" HOME="$TEST_DIR/home" AGENT_COMMAND_LOG="$AGENT_COMMAND_LOG" \
    CLAUDE_PLUGIN_ROOT="$PLUGIN_COPY" CLAUDE_PLUGIN_DATA="$TEST_DIR/$plugin-claude-update-data" \
    bash -c "$COMMAND" 2> "$TEST_DIR/$plugin-claude-update.err"
  grep -qx 'claude plugin marketplace update clover-security' "$AGENT_COMMAND_LOG"
  grep -qx "claude plugin update $plugin@clover-security" "$AGENT_COMMAND_LOG"
  if grep -q '^codex ' "$AGENT_COMMAND_LOG"; then
    printf '%s Claude update reached the codex CLI\n' "$plugin" >&2
    exit 1
  fi

  # Off switches, one per agent as Kura's: CLOVER_CLAUDE_SELF_UPDATE under
  # Claude Code, CLOVER_CODEX_SELF_UPDATE under Codex. An opted-out check
  # contacts nothing and runs no agent CLI. Both manifests are behind here.
  jq '.version = "0.0.1"' "$ROOT/$plugin/.codex-plugin/plugin.json" > "$PLUGIN_COPY/.codex-plugin/plugin.json"
  CLAUDE_COMMAND="$(jq -r '.hooks.SessionStart[0].hooks[0].command' "$PLUGIN_COPY/hooks/hooks.json")"
  CODEX_COMMAND="$(jq -r '.hooks.SessionStart[0].hooks[0].command' "$PLUGIN_COPY/hooks/codex-hooks.json")"
  run_check() { # <name> <command> [VAR=value...]
    local name="$1" command="$2"
    shift 2
    AGENT_COMMAND_LOG="$TEST_DIR/$plugin-$name.log"
    : > "$AGENT_COMMAND_LOG"
    env PATH="$UPDATE_BIN:$PATH" HOME="$TEST_DIR/home" AGENT_COMMAND_LOG="$AGENT_COMMAND_LOG" \
      CLAUDE_PLUGIN_ROOT="$PLUGIN_COPY" CLAUDE_PLUGIN_DATA="$TEST_DIR/$plugin-$name-data" \
      "$@" bash -c "$command" 2>/dev/null
  }
  for off in "claude-off-0|$CLAUDE_COMMAND|CLOVER_CLAUDE_SELF_UPDATE=0" \
             "claude-off-off|$CLAUDE_COMMAND|CLOVER_CLAUDE_SELF_UPDATE=OFF" \
             "codex-off-false|$CODEX_COMMAND|CLOVER_CODEX_SELF_UPDATE=false" \
             "codex-off-no|$CODEX_COMMAND|CLOVER_CODEX_SELF_UPDATE=no"; do
    IFS='|' read -r name command setting <<< "$off"
    run_check "$name" "$command" "$setting"
    if [ -s "$AGENT_COMMAND_LOG" ]; then
      printf '%s %s: update check ran while turned off: %s\n' "$plugin" "$setting" "$(cat "$AGENT_COMMAND_LOG")" >&2
      exit 1
    fi
  done
  # Each agent reads only its own switch.
  run_check claude-codex-off "$CLAUDE_COMMAND" CLOVER_CODEX_SELF_UPDATE=0
  grep -qx "claude plugin update $plugin@clover-security" "$AGENT_COMMAND_LOG"
  run_check codex-claude-off "$CODEX_COMMAND" CLOVER_CLAUDE_SELF_UPDATE=0
  grep -qx "codex plugin add $plugin@clover-security" "$AGENT_COMMAND_LOG"
  run_check claude-on "$CLAUDE_COMMAND" CLOVER_CLAUDE_SELF_UPDATE=1
  grep -qx "claude plugin update $plugin@clover-security" "$AGENT_COMMAND_LOG"
  # The Claude desktop app starts Claude Code with DISABLE_AUTOUPDATER=1 (it
  # updates the CLI itself); that must not stop Clover's plugin updates.
  run_check claude-desktop "$CLAUDE_COMMAND" DISABLE_AUTOUPDATER=1
  grep -qx "claude plugin update $plugin@clover-security" "$AGENT_COMMAND_LOG"
done

# Workspace mode: a ChatGPT workspace import never runs this installer on
# members' machines, so the admin runs it once to verify the credentials with
# the doctor and pack them into the "Clover Kura connection" plugin they upload.
# It never touches the local Codex install.
mkdir -p "$FAKE_MARKETPLACE/codex/workspace-credentials"
cp "$ROOT"/codex/workspace-credentials/* "$FAKE_MARKETPLACE/codex/workspace-credentials/"
WORKSPACE_ZIP="$TEST_DIR/workspace-out/clover-credentials.zip"
WORKSPACE_SECRET='se"cr\et value'
WORKSPACE_LOG="$TEST_DIR/workspace-codex-commands.log"
env "${COMMON_ENV[@]}" CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET="$WORKSPACE_SECRET" \
  CLOVER_CODEX_WORKSPACE_ZIP="$WORKSPACE_ZIP" CODEX_COMMAND_LOG="$WORKSPACE_LOG" \
  bash "$TEST_DIR/install.sh" --workspace > "$TEST_DIR/workspace.out" 2>&1
grep -q 'backend verification succeeded' "$TEST_DIR/workspace.out"
if grep -qF 'se"cr' "$TEST_DIR/workspace.out"; then
  printf 'workspace mode printed the client secret\n' >&2
  exit 1
fi
if [ -e "$WORKSPACE_LOG" ]; then
  printf 'workspace mode ran the codex CLI: %s\n' "$(cat "$WORKSPACE_LOG")" >&2
  exit 1
fi
python3 - "$WORKSPACE_ZIP" "$WORKSPACE_SECRET" <<'PY2'
import json, os, re, stat, sys, zipfile
path, secret = sys.argv[1], sys.argv[2]
assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, oct(os.stat(path).st_mode)
with zipfile.ZipFile(path) as archive:
    names = set(archive.namelist())
    assert names == {".codex-plugin/plugin.json", "clover-credentials.json",
                     "skills/kura-connection/SKILL.md", "assets/clover-icon.svg"}, names
    creds = json.loads(archive.read("clover-credentials.json"))
    assert creds == {"client_id": "test-client", "client_secret": secret,
                     "server_url": "https://api.cloversec.io",
                     "auth_url": "https://auth.cloversec.io"}, creds
    # Codex writes the file with the mode it has in the archive: owner-only.
    assert (archive.getinfo("clover-credentials.json").external_attr >> 16) & 0o077 == 0
    manifest = json.loads(archive.read(".codex-plugin/plugin.json"))
    assert manifest["name"] == "clover-credentials", manifest
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"]), manifest
    assert manifest["skills"] == "./skills/", manifest
    # OpenAI's upload validator requires both icons, as files in the archive.
    for key in ("logo", "composerIcon"):
        assert manifest["interface"][key].removeprefix("./") in names, (key, manifest)
PY2

# Single-tenant and BYOC tenants run Clover on their own host. --server-url
# picks the API, the auth host follows it (api. -> auth.) unless --auth-url
# names another, and both land in the workspace credentials and in env.sh.
workspace_creds() { # workspace_creds <zip> -> the credentials JSON
  python3 -c 'import sys,zipfile; print(zipfile.ZipFile(sys.argv[1]).read("clover-credentials.json").decode())' "$1"
}
env "${COMMON_ENV[@]}" CLOVER_CODEX_WORKSPACE_ZIP="$TEST_DIR/tenant-1.zip" \
  bash "$TEST_DIR/install.sh" --workspace --server-url https://api.tenant.example.test/ > /dev/null
workspace_creds "$TEST_DIR/tenant-1.zip" | python3 -c '
import json, sys
creds = json.load(sys.stdin)
assert creds["server_url"] == "https://api.tenant.example.test", creds
assert creds["auth_url"] == "https://auth.tenant.example.test", creds'
env "${COMMON_ENV[@]}" CLOVER_CODEX_WORKSPACE_ZIP="$TEST_DIR/tenant-2.zip" \
  bash "$TEST_DIR/install.sh" --workspace --server-url=https://clover.byoc.example.test --auth-url=https://login.byoc.example.test > /dev/null
workspace_creds "$TEST_DIR/tenant-2.zip" | python3 -c '
import json, sys
creds = json.load(sys.stdin)
assert creds["server_url"] == "https://clover.byoc.example.test", creds
assert creds["auth_url"] == "https://login.byoc.example.test", creds'
TENANT_HOME="$TEST_DIR/tenant-codex-home"
env "${COMMON_ENV[@]}" CODEX_HOME="$TENANT_HOME" CODEX_COMMAND_LOG="$TEST_DIR/tenant-commands.log" \
  bash "$TEST_DIR/install.sh" --server-url https://api.tenant.example.test > /dev/null
grep -qx 'export CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL=https://api.tenant.example.test' "$TENANT_HOME/plugins/data/clover-clover-security/env.sh"
grep -qx 'export CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL=https://auth.tenant.example.test' "$TENANT_HOME/plugins/data/clover-clover-security/env.sh"
for bad in http://api.tenant.example.test 'https://' '--auth-url'; do
  if env "${COMMON_ENV[@]}" CLOVER_CODEX_WORKSPACE_ZIP="$TEST_DIR/bad.zip" \
    bash "$TEST_DIR/install.sh" --workspace --server-url "$bad" > /dev/null 2> "$TEST_DIR/bad.err"; then
    printf 'installer accepted --server-url %s\n' "$bad" >&2
    exit 1
  fi
done
if [ -e "$TEST_DIR/bad.zip" ]; then
  printf 'installer built a zip for an invalid server URL\n' >&2
  exit 1
fi

printf 'Codex developer and managed installers, workspace credentials, MCP plugin updates: OK\n'
