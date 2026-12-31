#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT

if ! git -C "$ROOT" check-attr eol -- claude/scripts/setup.sh | grep -q 'eol: lf'; then
  echo "ERROR: shell scripts are not pinned to LF line endings for Git Bash" >&2
  exit 1
fi

# cmd.exe misparses LF-only batch files, so the .cmd files are stored with CRLF
# and git never converts them. Claude's plugin directory refuses a rule that
# does convert, such as "*.cmd text eol=crlf": the installed file could then
# differ from the one it validated.
for cmd_file in cursor/scripts/clover-hook.cmd copilot/scripts/clover-hook.cmd devin/scripts/clover-hook.cmd; do
  if ! git -C "$ROOT" check-attr text -- "$cmd_file" | grep -q 'text: unset'; then
    echo "ERROR: $cmd_file is not marked -text, so git may convert its line endings" >&2
    exit 1
  fi
  if grep -qv $'\r$' "$ROOT/$cmd_file"; then
    echo "ERROR: $cmd_file has a line without a CRLF ending" >&2
    exit 1
  fi
done
if grep -vE '^[[:space:]]*(#|$)' "$ROOT/.gitattributes" | grep -E '(^|[[:space:]])(text|eol|crlf)([[:space:]=]|$)' | grep -vqE '[[:space:]]eol=lf([[:space:]]|$)'; then
  echo "ERROR: .gitattributes has a line-ending rule without eol=lf, which Claude's plugin directory refuses" >&2
  exit 1
fi

# GNU sha256sum (Git Bash's included) prefixes the hash with "\" when the file
# name holds a backslash, and Claude Code exports CLAUDE_PLUGIN_ROOT as a
# native C:\... path, so hashing a file argument fails every checksum on
# Windows. Installers must hash from stdin.
if grep -nE '(sha256sum|shasum -a 256) +"\$' "$ROOT"/claude/scripts/*.sh "$ROOT"/codex/scripts/*.sh \
    "$ROOT"/devin/scripts/*.sh "$ROOT"/kiro/scripts/*.sh "$ROOT"/cursor/scripts/*.sh "$ROOT"/copilot/scripts/*.sh "$ROOT"/droid/scripts/*.sh; then
  echo "ERROR: hash files from stdin (sha256sum < \"\$file\"): a backslash path breaks the checksum on Windows" >&2
  exit 1
fi

MOCK_BIN="$TEST_DIR/mock-bin"
PLUGIN_ROOT="$TEST_DIR/plugin"
CLAUDE_DATA="$TEST_DIR/claude-data"
TEST_HOME="$TEST_DIR/home"

mkdir -p \
  "$MOCK_BIN" \
  "$PLUGIN_ROOT/.claude-plugin" \
  "$PLUGIN_ROOT/.cursor-plugin" \
  "$PLUGIN_ROOT/bin" \
  "$PLUGIN_ROOT/claude/scripts" \
  "$PLUGIN_ROOT/cursor/scripts" \
  "$PLUGIN_ROOT/devin/scripts" \
  "$PLUGIN_ROOT/.devin-plugin" \
  "$TEST_HOME"

cat > "$MOCK_BIN/uname" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  -s) printf '%s\n' "${TEST_UNAME_S:-MINGW64_NT-10.0-22631}" ;;
  -m) printf '%s\n' "${TEST_UNAME_M:-x86_64}" ;;
  *) exit 2 ;;
esac
EOF
chmod +x "$MOCK_BIN/uname"

cp "$ROOT/.claude-plugin/plugin.json" "$PLUGIN_ROOT/.claude-plugin/"
cp "$ROOT/.cursor-plugin/plugin.json" "$PLUGIN_ROOT/.cursor-plugin/"
cp "$ROOT/claude/scripts/setup.sh" "$PLUGIN_ROOT/claude/scripts/"
cp "$ROOT/claude/scripts/run-hook.sh" "$PLUGIN_ROOT/claude/scripts/"
cp "$ROOT/cursor/scripts/setup.sh" "$PLUGIN_ROOT/cursor/scripts/"
cp "$ROOT/cursor/scripts/run-hook.sh" "$PLUGIN_ROOT/cursor/scripts/"
cp "$ROOT/cursor/scripts/clover-hook.cmd" "$PLUGIN_ROOT/cursor/scripts/"
chmod +x "$PLUGIN_ROOT/cursor/scripts/clover-hook.cmd"
cp "$ROOT/devin/scripts/setup.sh" "$PLUGIN_ROOT/devin/scripts/"
cp "$ROOT/devin/scripts/run-hook.sh" "$PLUGIN_ROOT/devin/scripts/"
cp "$ROOT/devin/scripts/clover-hook.cmd" "$PLUGIN_ROOT/devin/scripts/"
cp "$ROOT/.devin-plugin/plugin.json" "$PLUGIN_ROOT/.devin-plugin/"
chmod +x "$PLUGIN_ROOT/devin/scripts/clover-hook.cmd"

cat > "$PLUGIN_ROOT/bin/clover-hook-windows-amd64.exe" <<'EOF'
#!/usr/bin/env bash
printf 'fake-hook:%s\n' "$*"
EOF
cat > "$PLUGIN_ROOT/bin/clover-hook-windows-arm64.exe" <<'EOF'
#!/usr/bin/env bash
printf 'fake-hook:%s\n' "$*"
EOF
cat > "$PLUGIN_ROOT/bin/clover-hook-darwin-arm64" <<'EOF'
#!/usr/bin/env bash
printf 'fake-hook:%s\n' "$*"
EOF
chmod +x "$PLUGIN_ROOT"/bin/*

# claude/scripts/setup.sh refuses to deploy a binary that is not in the tree's
# SHA-256 manifest, which assemble-plugin-tree.sh writes last. The fixture has
# to produce the same file or the deploy is refused before any assertion runs.
(
  cd "$PLUGIN_ROOT/bin"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum clover-hook-* > checksums.sha256
  else
    shasum -a 256 clover-hook-* > checksums.sha256
  fi
)

for target in clover-hook-windows-amd64.exe clover-hook-windows-arm64.exe; do
  if ! grep -q "$target" "$ROOT/.github/workflows/release.yml"; then
    echo "ERROR: release workflow does not require $target" >&2
    exit 1
  fi
  if ! grep -q "${target#clover-hook-}" "$ROOT/claude/scripts/build-org-zip.sh"; then
    echo "ERROR: offline bundle does not include $target" >&2
    exit 1
  fi
done

if [ "$(jq '[.. | objects | select(.type? == "command") | .shell? // empty] | all(. == "bash")' "$ROOT/claude/hooks/hooks.json")" != "true" ]; then
  echo "ERROR: Claude hooks do not force the Git Bash execution path" >&2
  exit 1
fi
# Cursor runs Windows hook commands through PowerShell, so a command that
# names bash or a .sh spawns a visible Git Bash console there. Every hook must
# instead dispatch through the clover-hook.cmd polyglot, whose first line hands
# POSIX straight to the existing shell scripts (unchanged for macOS/Linux).
if [ "$(jq '[.. | objects | .command? // empty] | map(select(length > 0)) | all(contains("/cursor/scripts/clover-hook.cmd\""))' "$ROOT/cursor/hooks/hooks.json")" != "true" ]; then
  echo "ERROR: Cursor hooks do not all dispatch through clover-hook.cmd" >&2
  exit 1
fi
if [ "$(jq '[.. | objects | .command? // empty] | map(select(test("bash|\\.sh"))) | length' "$ROOT/cursor/hooks/hooks.json")" != "0" ]; then
  echo "ERROR: a Cursor hook command names bash or a .sh, which spawns Git Bash on Windows" >&2
  exit 1
fi

# The polyglot's first line must route POSIX to the existing scripts, and the
# batch half must reach the per-arch Windows executable, never bash.
if [ "$(jq '[.. | objects | .command? // empty] | map(select(length > 0)) | all(contains("/scripts/clover-hook.cmd\""))' "$ROOT/hooks.json")" != "true" ]; then
  echo "ERROR: Devin hooks do not all dispatch through clover-hook.cmd" >&2
  exit 1
fi
if [ "$(jq '[.. | objects | .command? // empty] | map(select(test("bash|\\.sh"))) | length' "$ROOT/hooks.json")" != "0" ]; then
  echo "ERROR: a Devin hook command names bash or a .sh, which spawns Git Bash on Windows" >&2
  exit 1
fi
# apply_patch writes files too, and plan mode writes the plan with write_plan;
# leaving either out of the matcher is a hole the gate cannot see, because the
# hook simply never fires for those writes.
if [ "$(jq -r '[.PreToolUse[] | select(any(.hooks[]; .command | endswith("\" review-write"))) | .matcher] | join(",")' "$ROOT/hooks.json")" != "write|edit|apply_patch|write_plan|exec" ]; then
  echo "ERROR: Devin plan gate does not cover write|edit|apply_patch|write_plan|exec" >&2
  exit 1
fi
# Devin cloud writes every file through exec: a write the command does not
# spell out is caught after it by review-exec, so its PostToolUse must stay.
if [ "$(jq -r '[.PostToolUse[] | select(any(.hooks[]; .command | endswith("\" review-exec"))) | "\(.matcher) \(.hooks[0].command)"] | join(",")' "$ROOT/hooks.json")" != 'exec "${CLOVER_DEVIN_ROOT:-${DEVIN_PLUGIN_ROOT}/devin}/scripts/clover-hook.cmd" review-exec' ]; then
  echo "ERROR: Devin exec PostToolUse gate is missing or does not dispatch review-exec" >&2
  exit 1
fi
if [ ! -x "$ROOT/devin/scripts/clover-hook.cmd" ]; then
  echo "ERROR: devin clover-hook.cmd is not executable (POSIX runs it directly)" >&2
  exit 1
fi
for sub in devin-setup devin-log-prompt devin-review-write devin-review-exec devin-check-update; do
  if ! grep -q "$sub" "$ROOT/devin/scripts/clover-hook.cmd"; then
    echo "ERROR: devin clover-hook.cmd does not map to $sub" >&2
    exit 1
  fi
done
if ! grep -q 'clover-hook-windows-%ARCH%\.exe' "$ROOT/devin/scripts/clover-hook.cmd"; then
  echo "ERROR: devin clover-hook.cmd does not select a per-arch Windows build" >&2
  exit 1
fi
devin_first_line="$(head -1 "$ROOT/devin/scripts/clover-hook.cmd" | tr -d '\r')"
case "$devin_first_line" in
  :*setup.sh*run-hook.sh*\#) ;;
  *)
    echo "ERROR: devin clover-hook.cmd line 1 is not the POSIX dispatch polyglot" >&2
    exit 1
    ;;
esac
if tail -n +2 "$ROOT/devin/scripts/clover-hook.cmd" | grep -i "bash" | grep -vq "rem"; then
  echo "ERROR: the Windows batch half of devin clover-hook.cmd invokes bash" >&2
  exit 1
fi

first_line="$(head -1 "$ROOT/cursor/scripts/clover-hook.cmd" | tr -d '\r')"
case "$first_line" in
  :*setup.sh*run-hook.sh*\#) ;;
  *)
    echo "ERROR: clover-hook.cmd line 1 is not the POSIX dispatch polyglot: $first_line" >&2
    exit 1
    ;;
esac
if [ "$(sed -n '2p' "$ROOT/cursor/scripts/clover-hook.cmd" | tr -d '\r')" != "@echo off" ]; then
  echo "ERROR: clover-hook.cmd does not silence echo on line 2" >&2
  exit 1
fi
if ! grep -q 'clover-hook-windows-%ARCH%\.exe' "$ROOT/cursor/scripts/clover-hook.cmd"; then
  echo "ERROR: clover-hook.cmd does not select a per-arch Windows build" >&2
  exit 1
fi
# Line 1 must keep invoking the scripts through bash: they use pipefail, a
# bashism a dash /bin/sh rejects, and the old hooks.json always ran them via
# bash. cmd.exe never executes line 1, so this cannot reach Windows.
case "$first_line" in
  *"exec bash"*) ;;
  *)
    echo "ERROR: the POSIX branch no longer runs the scripts through bash" >&2
    exit 1
    ;;
esac
# The batch half (everything after line 1) must never reach for bash.
if tail -n +2 "$ROOT/cursor/scripts/clover-hook.cmd" | grep -i "bash" | grep -vq "rem"; then
  echo "ERROR: the Windows batch half of clover-hook.cmd invokes bash" >&2
  exit 1
fi
for sub in cursor-setup cursor-log-prompt cursor-review-plan-stop; do
  if ! grep -q "$sub" "$ROOT/cursor/scripts/clover-hook.cmd"; then
    echo "ERROR: clover-hook.cmd does not map to $sub" >&2
    exit 1
  fi
done
if [ ! -x "$ROOT/cursor/scripts/clover-hook.cmd" ]; then
  echo "ERROR: clover-hook.cmd is not executable (POSIX runs it directly)" >&2
  exit 1
fi

PATH="$MOCK_BIN:$PATH" \
HOME="$TEST_HOME" \
CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" \
CLAUDE_PLUGIN_DATA="$CLAUDE_DATA" \
TEST_UNAME_S="MINGW64_NT-10.0-22631" \
TEST_UNAME_M="x86_64" \
  bash "$PLUGIN_ROOT/claude/scripts/setup.sh"

if [ ! -x "$CLAUDE_DATA/bin/clover-hook.exe" ]; then
  echo "ERROR: Claude setup did not deploy clover-hook.exe on Windows" >&2
  exit 1
fi

claude_output="$(
  PATH="$MOCK_BIN:$PATH" \
  HOME="$TEST_HOME" \
  CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" \
  CLAUDE_PLUGIN_DATA="$CLAUDE_DATA" \
  TEST_UNAME_S="MINGW64_NT-10.0-22631" \
  TEST_UNAME_M="x86_64" \
    bash "$PLUGIN_ROOT/claude/scripts/run-hook.sh" review-plan
)"
if [ "$claude_output" != "fake-hook:review-plan" ]; then
  echo "ERROR: Claude dispatcher did not execute clover-hook.exe: $claude_output" >&2
  exit 1
fi

UNIX_DATA="$TEST_DIR/unix-data"
PATH="$MOCK_BIN:$PATH" \
HOME="$TEST_HOME" \
CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT" \
CLAUDE_PLUGIN_DATA="$UNIX_DATA" \
TEST_UNAME_S="Darwin" \
TEST_UNAME_M="arm64" \
  bash "$PLUGIN_ROOT/claude/scripts/setup.sh"
if [ ! -x "$UNIX_DATA/bin/clover-hook" ]; then
  echo "ERROR: Claude setup regressed the extensionless macOS binary path" >&2
  exit 1
fi

cursor_output="$(
  printf '{}\n' | \
    PATH="$MOCK_BIN:$PATH" \
    HOME="$TEST_HOME" \
    CURSOR_PLUGIN_ROOT="$PLUGIN_ROOT" \
    TEST_UNAME_S="MSYS_NT-10.0-22631" \
    TEST_UNAME_M="aarch64" \
      bash "$PLUGIN_ROOT/cursor/scripts/setup.sh"
)"
case "$cursor_output" in
  *"clover-hook-windows-arm64.exe"*) ;;
  *)
    echo "ERROR: Cursor setup did not select the Windows ARM64 executable: $cursor_output" >&2
    exit 1
    ;;
esac

cursor_error="$TEST_DIR/cursor.err"
cursor_result="$(
  printf '{"tool_name":"NotCreatePlan"}\n' | \
    PATH="$MOCK_BIN:$PATH" \
    HOME="$TEST_HOME" \
    CURSOR_PLUGIN_ROOT="$PLUGIN_ROOT" \
    TEST_UNAME_S="MINGW64_NT-10.0-22631" \
    TEST_UNAME_M="x86_64" \
      bash "$PLUGIN_ROOT/cursor/scripts/run-hook.sh" review-plan 2>"$cursor_error"
)"
# A tool other than CreatePlan passes through silently: the shim never grants
# a permission (cursor-pretool-no-allow.sh).
if [ -n "$cursor_result" ]; then
  echo "ERROR: Cursor dispatcher returned an unexpected result: $cursor_result" >&2
  exit 1
fi
if grep -q "missing jq or binary" "$cursor_error"; then
  echo "ERROR: Cursor dispatcher could not locate the Windows executable" >&2
  exit 1
fi

# The polyglot's POSIX branch must hand off to the existing scripts unchanged:
# `setup` routes to setup.sh, anything else to run-hook.sh.
cmd_setup="$(
  printf '{}\n' | \
    PATH="$MOCK_BIN:$PATH" \
    HOME="$TEST_HOME" \
    CURSOR_PLUGIN_ROOT="$PLUGIN_ROOT" \
    TEST_UNAME_S="Darwin" \
    TEST_UNAME_M="arm64" \
      "$PLUGIN_ROOT/cursor/scripts/clover-hook.cmd" setup
)"
case "$cmd_setup" in
  *"clover-hook-darwin-arm64"*) ;;
  *)
    echo "ERROR: clover-hook.cmd setup did not reach setup.sh: $cmd_setup" >&2
    exit 1
    ;;
esac

cmd_prompt="$(
  printf '{"prompt":"hi"}\n' | \
    PATH="$MOCK_BIN:$PATH" \
    HOME="$TEST_HOME" \
    CURSOR_PLUGIN_ROOT="$PLUGIN_ROOT" \
    TEST_UNAME_S="Darwin" \
    TEST_UNAME_M="arm64" \
      "$PLUGIN_ROOT/cursor/scripts/clover-hook.cmd" log-prompt
)"
if [ "$cmd_prompt" != '{"continue":true}' ]; then
  echo "ERROR: clover-hook.cmd log-prompt did not reach run-hook.sh: $cmd_prompt" >&2
  exit 1
fi

devin_cmd_prompt="$(
  printf '{"prompt":"hi","session_id":"s"}\n' | \
    PATH="$MOCK_BIN:$PATH" \
    HOME="$TEST_HOME" \
    DEVIN_PLUGIN_ROOT="$PLUGIN_ROOT" \
    CLOVER_HOOK_BIN="$MOCK_BIN/fake-clover-hook" \
    TEST_UNAME_S="Darwin" \
    TEST_UNAME_M="arm64" \
      "$PLUGIN_ROOT/devin/scripts/clover-hook.cmd" log-prompt 2>&1
)"
case "$devin_cmd_prompt" in
  *"not found"*)
    echo "ERROR: devin clover-hook.cmd did not reach run-hook.sh: $devin_cmd_prompt" >&2
    exit 1
    ;;
esac

echo "Windows marketplace support checks passed."
