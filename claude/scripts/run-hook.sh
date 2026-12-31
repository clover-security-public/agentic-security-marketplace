#!/usr/bin/env bash
# Wrapper invoked by every Claude Code hook event. Plugin-level hooks
# (UserPromptSubmit, PreToolUse) get CLAUDE_PLUGIN_DATA injected by Claude Code;
# skill-scoped hooks (Stop, PostToolUse defined inside SKILL.md frontmatter) do
# not. When CLAUDE_PLUGIN_DATA is missing, fall back to this install's own
# plugin data directory under ~/.claude/plugins/data/.
# When this launcher started, so the binary's hook_duration log line can report
# the time spent here before it ran (since_launch_ms). Only bash 5 has the clock
# for it ($EPOCHREALTIME); macOS's bash 3.2 reports nothing rather than fork date
# on every hook for a value up to a second high.
if [ -n "${EPOCHREALTIME:-}" ]; then export CLOVER_HOOK_LAUNCHED_AT="$EPOCHREALTIME"; else unset CLOVER_HOOK_LAUNCHED_AT; fi

# The payload is read here, for the Grok Build check below, and handed to the
# binary unchanged.
HOOK_INPUT="$(cat)"

PLUGIN_VERSION=$(grep -o '"version"[[:space:]]*:[[:space:]]*"[^"]*"' "${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json" 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
HOOK_PLUGIN_NAME=$(grep -o '"name"[[:space:]]*:[[:space:]]*"[^"]*"' "${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json" 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
[ -n "$HOOK_PLUGIN_NAME" ] || HOOK_PLUGIN_NAME="clover"
# Marketplace name follows the channel, which the version suffix encodes
# (public is the default for anything unrecognized).
case "$PLUGIN_VERSION" in
  *-beta*)  HOOK_MARKETPLACE_NAME="clover-security-beta" ;;
  *-local*) HOOK_MARKETPLACE_NAME="clover-security-local" ;;
  *)        HOOK_MARKETPLACE_NAME="clover-security" ;;
esac
# Claude Code keeps a plugin's data in ~/.claude/plugins/data/<plugin id>, the
# id <name>@<marketplace> with every other character made a dash
# (clover-clover-security-beta). Never another *clover* directory: that may be
# another channel's install, with its own binary and credentials.
if [ -z "${CLAUDE_PLUGIN_DATA}" ]; then
    export CLAUDE_PLUGIN_DATA="${HOME}/.claude/plugins/data/$(printf '%s-%s' "$HOOK_PLUGIN_NAME" "$HOOK_MARKETPLACE_NAME" | sed 's/[^A-Za-z0-9_-]/-/g')"
fi

# Self-bootstrap. If the plugin was enabled (or auto-updated) mid-session,
# SessionStart never fired with the plugin loaded, so setup.sh never ran
# and the binary was never deployed — making every hook event silently
# no-op. Run setup.sh on demand whenever the binary is missing or stale.
# Its output goes to stderr: stdout is the hook's decision, and anything ahead
# of the binary's JSON makes Claude Code drop a deny.
EXE_SUFFIX=""
case "$(uname -s | tr '[:upper:]' '[:lower:]')" in
    mingw*|msys*|cygwin*|windows_nt*) EXE_SUFFIX=".exe" ;;
esac
BINARY="${CLAUDE_PLUGIN_DATA}/bin/clover-hook${EXE_SUFFIX}"
VERSION_FILE="${CLAUDE_PLUGIN_DATA}/bin/.version"

# Grok Build (formerly Cursor) runs an imported Claude plugin's hooks too, with
# its own payload, which carries a top-level cursor_version; Claude Code never
# sends one. The Cursor plugin owns Grok, so this call is left alone: no
# output, exit 0, no setup, no credentials, no hook. A cheap regex flags the
# key ("cursor_version" then a colon; quoted inside a string value, as in a
# file or a prompt, its quotes are escaped and it does not match); the binary
# then checks that it is a top-level key (json-has-key: 0 yes, 3 no), since a
# Claude tool's own input may nest one. A binary that cannot answer (missing,
# or too old for the command) leaves the regex's verdict.
if printf '%s' "$HOOK_INPUT" | grep -Eq '"cursor_version"[[:space:]]*:'; then
    if [ -x "$BINARY" ]; then
        printf '%s' "$HOOK_INPUT" | "$BINARY" json-has-key cursor_version >/dev/null 2>&1
        has_key=$?
    else
        has_key=0
    fi
    [ "$has_key" = 3 ] || exit 0
fi
# A self-updated binary (check-update) runs ahead of the plugin it came from;
# the bundled copy is deployed only when the plugin is the newer of the two.
plugin_is_newer() {
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}
if [ ! -x "$BINARY" ] || plugin_is_newer "$PLUGIN_VERSION" "$(cat "$VERSION_FILE" 2>/dev/null)"; then
    CLOVER_SETUP_FOR="${1:-}" bash "${CLAUDE_PLUGIN_ROOT}/claude/scripts/setup.sh" </dev/null >&2
fi
# claude-plugin/ downloads its program in the background. Until it is there, no hook
# has anything to do.
if [ ! -x "$BINARY" ] && [ -f "${CLAUDE_PLUGIN_ROOT}/programs/checksums.sha256" ]; then
    exit 0
fi

# >>> marketplace installs only (scripts/assemble-claude-plugin.sh drops this)
# Registry self-heal trigger. For users stuck in split-brain state
# (installed_plugins.json missing the clover entry), the SessionStart
# hook never fires for the plugin, so setup.sh never runs, so the
# self-heal block inside setup.sh — which would write the missing
# entry — is unreachable. This is the only execution path that DOES
# fire in that state, because Claude Code's hook dispatch keeps
# routing through the deployed binary path. setup.sh is fully
# idempotent — its self-heal block is a no-op on machines where the
# registry entry already exists and is valid. See the matching block
# in setup.sh and its TODO(clover-coding-plugin) for removal criteria.
REGISTRY="${HOME}/.claude/plugins/installed_plugins.json"
if [ ! -f "$REGISTRY" ] || ! grep -q "\"${HOOK_PLUGIN_NAME}@${HOOK_MARKETPLACE_NAME}\"" "$REGISTRY" 2>/dev/null; then
    bash "${CLAUDE_PLUGIN_ROOT}/claude/scripts/setup.sh" </dev/null >/dev/null 2>&1 || true
fi
# <<< marketplace installs only

. "${CLAUDE_PLUGIN_DATA}/env.sh" 2>/dev/null
exec "$BINARY" "$@" <<<"$HOOK_INPUT"
