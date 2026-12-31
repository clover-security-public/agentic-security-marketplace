#!/usr/bin/env bash
# Factory Droid packaging: the manifests Droid reads, the hooks it runs, and the
# launcher between them and the binary.
#
# Droid resolves a plugin's manifest and a marketplace from .factory-plugin/
# before .claude-plugin/, so the .factory-plugin/ pair is what keeps Droid off
# the Claude hooks, whose tool names (ExitPlanMode, Write, Bash) never match
# Droid's. Beside the manifest's hooks file Droid also loads the plugin root's
# hooks/hooks.json or, without one, its hooks.json — which is Devin's here and
# fails under Droid on every event. The empty hooks/hooks.json is what keeps
# Droid off it (verified on Droid 1.41.0).
#
# Droid blocks an event on exit 2 and shows a hook error on any other non-zero
# exit, so every launcher path here must end in exit 0 with nothing on stdout
# but the binary's own output.
#
# Run from anywhere: bash tests/droid-support.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_DIR="$(mktemp -d)"
trap 'rm -rf "$TEST_DIR"' EXIT

fail() { printf 'droid-support: %s\n' "$*" >&2; exit 1; }

bash -n "$ROOT/droid/scripts/run-hook.sh" "$ROOT/droid/scripts/configure.sh"
for f in "$ROOT/droid/scripts/run-hook.sh" "$ROOT/droid/scripts/configure.sh"; do
  [ -x "$f" ] || fail "$f is not executable"
done

# --- manifests and hooks ------------------------------------------------------
python3 - "$ROOT" <<'PY'
import json, pathlib, re, sys
root = pathlib.Path(sys.argv[1])
load = lambda p: json.loads((root / p).read_text())

claude_plugin = load(".claude-plugin/plugin.json")
claude_market = load(".claude-plugin/marketplace.json")
plugin = load(".factory-plugin/plugin.json")
market = load(".factory-plugin/marketplace.json")

assert plugin["name"] == claude_plugin["name"] == "clover", plugin["name"]
assert plugin["version"] == claude_plugin["version"], (plugin["version"], claude_plugin["version"])
# Droid reads a hooks path only when it starts with ./ and stays in the plugin.
assert plugin["hooks"] == "./droid/hooks/hooks.json", plugin.get("hooks")
assert (root / plugin["hooks"]).is_file()

# Droid loads hooks/hooks.json ahead of the root hooks.json, Devin's. It must
# stay there and stay empty: Claude Code, Cursor and Devin load it as well.
assert (root / "hooks.json").is_file(), "the root hooks.json (Devin's) is what the empty hooks/hooks.json shields Droid from"
# {"hooks": {}} and not {}: Claude Code refuses a hooks file without the key.
assert load("hooks/hooks.json") == {"hooks": {}}, "hooks/hooks.json must define no hook for any agent"

assert market["name"] == claude_market["name"], (market["name"], claude_market["name"])
assert [p["name"] for p in market["plugins"]] == ["clover"], market["plugins"]
entry = market["plugins"][0]
claude_entry = next(p for p in claude_market["plugins"] if p["name"] == "clover")
assert entry["version"] == claude_plugin["version"], entry["version"]
# The release pins only the Claude entry's source to its tag's commit (sha);
# pinning Droid's too would count as a clover change and cut another release.
def unpinned(source):
    return {k: v for k, v in source.items() if k != "sha"} if isinstance(source, dict) else source
assert entry["source"] == unpinned(claude_entry["source"]), (entry["source"], claude_entry["source"])
assert "hooks" not in entry, "the Droid marketplace entry must not inline hooks"

# Droid reads a hooks file only with its events under a top-level "hooks" key.
hooks = load("droid/hooks/hooks.json")
assert set(hooks) == {"hooks"}, set(hooks)
events = hooks["hooks"]
assert set(events) == {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"}, set(events)

def subcommands(group):
    subs = []
    for hook in group["hooks"]:
        prefix = 'bash "${DROID_PLUGIN_ROOT}/droid/scripts/run-hook.sh" '
        assert hook["command"].startswith(prefix), hook["command"]
        # Droid runs command hooks only, and documents no async flag.
        assert hook["type"] == "command" and "async" not in hook, hook
        assert hook.get("timeout", 0) > 0, hook
        subs.append(hook["command"][len(prefix):])
    return subs

def only_group(event):
    assert len(events[event]) == 1 and "matcher" not in events[event][0], events[event]
    return events[event][0]

assert subcommands(only_group("SessionStart")) == ["setup", "session-baseline", "check-update"]
assert subcommands(only_group("UserPromptSubmit")) == ["log-prompt"]
assert subcommands(only_group("Stop")) == ["stop-implementation-review"]
# The Stop hook polls a review for up to 90s; Droid's default timeout is 60s.
assert only_group("Stop")["hooks"][0]["timeout"] >= 120

# A matcher of letters, digits and _-|, is a list of exact tool names; any
# other is an unanchored JavaScript regex.
def matches(matcher, tool):
    if re.fullmatch(r"[A-Za-z0-9_\-|,]+", matcher):
        return tool in re.split(r"[|,]", matcher)
    return re.search(matcher, tool) is not None

gates = {group["matcher"]: subcommands(group) for group in events["PreToolUse"]}
assert gates == {
    "ExitSpecMode": ["review-plan"],
    "Create|Edit|ApplyPatch": ["should-review-plan"],
    "Execute": ["snapshot-working-tree"],
}, gates
for group in events["PreToolUse"]:
    if group["matcher"] != "Execute":
        # Droid's default is 60s and a timeout fails open — mid-review.
        assert group["hooks"][0]["timeout"] >= 300, group
for tool in ("Create", "Edit", "ApplyPatch"):
    assert matches("Create|Edit|ApplyPatch", tool), tool
for tool in ("Read", "Execute", "CreateIssue", "github___create_pull_request"):
    assert not matches("Create|Edit|ApplyPatch", tool), f"write gate must not fire on {tool}"

assert len(events["PostToolUse"]) == 1, events["PostToolUse"]
used = events["PostToolUse"][0]
assert subcommands(used) == ["mark-session-edit"]
for tool in ("Create", "Edit", "ApplyPatch", "Execute", "github___create_pull_request", "gitlab___create_merge_request"):
    assert matches(used["matcher"], tool), f"edit tracking must fire on {tool}"
for tool in ("Read", "Grep", "ExitSpecMode", "Task", "ExecuteV2", "github___get_pull_request"):
    assert not matches(used["matcher"], tool), f"edit tracking must not fire on {tool}"
PY

# --- launcher -----------------------------------------------------------------
FAKE_TREE="$TEST_DIR/tree"
mkdir -p "$FAKE_TREE/.claude-plugin" "$FAKE_TREE/claude/scripts" "$FAKE_TREE/droid/scripts" "$FAKE_TREE/bin"
cp "$ROOT/.claude-plugin/plugin.json" "$FAKE_TREE/.claude-plugin/plugin.json"
cp "$ROOT/claude/scripts/setup.sh" "$FAKE_TREE/claude/scripts/setup.sh"
cp "$ROOT/droid/scripts/run-hook.sh" "$ROOT/droid/scripts/configure.sh" "$FAKE_TREE/droid/scripts/"

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$OS" in darwin*) OS=darwin ;; linux*) OS=linux ;; esac
ARCH="$(uname -m)"
case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; esac
BINARY_NAME="clover-hook-${OS}-${ARCH}"

# The fake binary records how it was called and answers like the real one.
write_fake_binary() {
  cat > "$FAKE_TREE/bin/$BINARY_NAME" <<EOF
#!/usr/bin/env bash
{ printf 'argv=%s\n' "\$*"; printf 'stdin=%s\n' "\$(cat)"; printf 'client=%s\n' "\${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID:-}"; printf 'build=$1\n'; } >> "\$FAKE_LOG"
printf '%s' "\${FAKE_STDOUT:-}"
exit "\${FAKE_EXIT:-0}"
EOF
  chmod +x "$FAKE_TREE/bin/$BINARY_NAME"
  (
    cd "$FAKE_TREE/bin"
    if command -v sha256sum >/dev/null; then sha256sum "$BINARY_NAME" > checksums.sha256
    else shasum -a 256 "$BINARY_NAME" > checksums.sha256; fi
  )
}
write_fake_binary one

DATA="$TEST_DIR/data"
FAKE_LOG="$TEST_DIR/fake.log"
# Only the variables Droid sets for a plugin hook, with CLAUDE_* aliases that
# point somewhere else, as in a Droid started from inside a Claude Code session:
# the launcher must follow the DROID_* names.
launch() {
  env -i PATH="$PATH" HOME="$TEST_DIR/home" FAKE_LOG="$FAKE_LOG" \
    DROID_PLUGIN_ROOT="$FAKE_TREE" DROID_PLUGIN_DATA="$DATA" \
    CLAUDE_PLUGIN_ROOT="$TEST_DIR/claude-root" CLAUDE_PLUGIN_DATA="$TEST_DIR/claude-data" "$@"
}
run_hook() { bash "$FAKE_TREE/droid/scripts/run-hook.sh" "$@"; }

# First hook of a session deploys the verified binary and forwards stdin.
out="$(printf '%s' '{"tool_name":"ExitSpecMode"}' | launch FAKE_STDOUT='{"permissionDecision":"deny"}' \
  bash "$FAKE_TREE/droid/scripts/run-hook.sh" review-plan 2>/dev/null)"
[ "$out" = '{"permissionDecision":"deny"}' ] || fail "decision not passed through: $out"
[ -x "$DATA/bin/clover-hook" ] || fail "binary was not deployed to the plugin data dir"
[ ! -e "$TEST_DIR/claude-data" ] || fail "the launcher followed the CLAUDE_* aliases instead of the DROID_* names"
grep -qx 'argv=droid-review-plan' "$FAKE_LOG" || fail "review-plan did not reach droid-review-plan: $(cat "$FAKE_LOG")"
grep -qx 'stdin={"tool_name":"ExitSpecMode"}' "$FAKE_LOG" || fail "stdin was not forwarded"

for sub in setup check-update session-baseline log-prompt should-review-plan snapshot-working-tree mark-session-edit stop-implementation-review; do
  : > "$FAKE_LOG"
  printf '{}' | launch bash "$FAKE_TREE/droid/scripts/run-hook.sh" "$sub" >/dev/null 2>&1
  grep -qx "argv=droid-$sub" "$FAKE_LOG" || fail "$sub did not reach droid-$sub"
done

# A crashing binary must neither block the event (exit 2) nor show a hook error.
set +e
out="$(printf '{}' | launch FAKE_EXIT=3 bash "$FAKE_TREE/droid/scripts/run-hook.sh" should-review-plan 2>/dev/null)"
status=$?
set -e
[ "$status" -eq 0 ] || fail "launcher exited $status when the binary failed"

# Credentials written by configure.sh reach the binary.
: > "$FAKE_LOG"
printf "export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID='from-env-sh'\n" > "$DATA/env.sh"
printf '{}' | launch bash "$FAKE_TREE/droid/scripts/run-hook.sh" log-prompt >/dev/null 2>&1
grep -qx 'client=from-env-sh' "$FAKE_LOG" || fail "env.sh was not sourced"
rm -f "$DATA/env.sh"

# Unknown subcommands, and a missing data dir, fail open without the binary.
: > "$FAKE_LOG"
out="$(printf '{}' | launch bash "$FAKE_TREE/droid/scripts/run-hook.sh" no-such-hook 2>/dev/null)"
[ -z "$out" ] && [ ! -s "$FAKE_LOG" ] || fail "unknown subcommand ran the binary or printed: $out"
out="$(printf '{}' | env -i PATH="$PATH" HOME="$TEST_DIR/home" FAKE_LOG="$FAKE_LOG" \
  bash "$FAKE_TREE/droid/scripts/run-hook.sh" review-plan 2>&1)"
case "$out" in *'fail-open'*) ;; *) fail "missing data dir did not fail open: $out" ;; esac
[ ! -s "$FAKE_LOG" ] || fail "binary ran without a data dir"

# A newer tree (droid plugin update) redeploys; an equal one does not.
python3 - "$FAKE_TREE/.claude-plugin/plugin.json" <<'PY'
import json, sys
p = sys.argv[1]; m = json.load(open(p)); m["version"] = "99.0.0"; json.dump(m, open(p, "w"))
PY
write_fake_binary two
: > "$FAKE_LOG"
printf '{}' | launch bash "$FAKE_TREE/droid/scripts/run-hook.sh" log-prompt >/dev/null 2>&1
grep -qx 'build=two' "$FAKE_LOG" || fail "an updated tree did not redeploy the binary"
[ "$(cat "$DATA/bin/.version")" = "99.0.0" ] || fail "redeploy did not record the tree version"

# A tree whose binary fails its checksum deploys nothing and prints nothing:
# SessionStart stdout reaches the model.
BROKEN_DATA="$TEST_DIR/broken-data"
printf 'tampered' >> "$FAKE_TREE/bin/$BINARY_NAME"
set +e
out="$(printf '{}' | env -i PATH="$PATH" HOME="$TEST_DIR/home" FAKE_LOG="$FAKE_LOG" \
  DROID_PLUGIN_ROOT="$FAKE_TREE" DROID_PLUGIN_DATA="$BROKEN_DATA" \
  bash "$FAKE_TREE/droid/scripts/run-hook.sh" setup 2>/dev/null)"
status=$?
set -e
[ "$status" -eq 0 ] && [ -z "$out" ] || fail "tampered tree: status=$status stdout=$out"
[ ! -e "$BROKEN_DATA/bin/clover-hook" ] || fail "a binary failing its checksum was deployed"

# --- configure.sh -------------------------------------------------------------
CONFIG_DATA="$TEST_DIR/config data"
env -i PATH="$PATH" HOME="$TEST_DIR/home" \
  CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=test-client CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=test-secret \
  bash "$ROOT/droid/scripts/configure.sh" "$CONFIG_DATA" --from-env >/dev/null
python3 - "$CONFIG_DATA/env.sh" <<'PY'
import os, stat, sys
path = sys.argv[1]
assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, oct(os.stat(path).st_mode)
content = open(path).read()
assert "export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=test-client" in content, content
assert "export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=test-secret" in content, content
PY

# Droid's data dir name cannot be told from the tree, so it is always passed.
set +e
env -i PATH="$PATH" HOME="$TEST_DIR/home" bash "$ROOT/droid/scripts/configure.sh" --from-env >/dev/null 2>&1
status=$?
set -e
[ "$status" -eq 2 ] || fail "configure.sh without a data dir must exit 2, got $status"

printf 'Droid packaging and launcher: OK\n'
