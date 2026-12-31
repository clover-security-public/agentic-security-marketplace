#!/bin/bash
# Deploys the clover-hook binary bundled with the plugin tree (release-download
# fallback on the public channel only). Uses ${CLAUDE_PLUGIN_DATA} for
# persistent storage across plugin updates.

# Grok Build (formerly Cursor) runs an imported Claude plugin's hooks too, this
# SessionStart among them, with a payload carrying a top-level cursor_version
# that Claude Code never sends. The Cursor plugin owns Grok: leave such a call
# alone, deploying nothing (run-hook.sh does the same for every other hook).
# Read only from a pipe, and for at most a second, so a manual run or a caller
# whose stdin never closes is not held up; the launcher's own calls hand this
# script /dev/null. Only as Claude's own hook: the Copilot launcher and Codex's
# setup (CLOVER_SKIP_CLAUDE_REGISTRY=1) run it with their own hook's payload on
# stdin, which their binary still has to read.
if [ -z "${CLOVER_SKIP_CLAUDE_REGISTRY:-}" ] && [ ! -t 0 ]; then
  IFS= read -r -d '' -t 1 SETUP_INPUT || true
  if printf '%s' "${SETUP_INPUT:-}" | grep -Eq '"cursor_version"[[:space:]]*:'; then
    exit 0
  fi
fi

# Public repo for the release-asset fallback path.
REPO="clover-security-public/agentic-security-marketplace"

# Channel identity, derived from the plugin version: the release train encodes
# it (X.Y.Z-beta.N = org ring, -local = developer build, plain X.Y.Z = public).
# Public is the default — a plain version, a legacy tree, or anything
# unrecognized behaves exactly as the shipped public plugin always has.
PLUGIN_NAME=$(grep -o '"name"[[:space:]]*:[[:space:]]*"[^"]*"' "${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json" 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
FULL_VERSION=$(grep -o '"version"[[:space:]]*:[[:space:]]*"[^"]*"' "${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json" 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
[ -n "$PLUGIN_NAME" ] || PLUGIN_NAME="clover"
case "$FULL_VERSION" in
  *-beta*)  CHANNEL="beta";   MARKETPLACE_NAME="clover-security-beta" ;;
  *-local*) CHANNEL="local";  MARKETPLACE_NAME="clover-security-local" ;;
  *)        CHANNEL="public"; MARKETPLACE_NAME="clover-security" ;;
esac
REGISTRY_KEY="${PLUGIN_NAME}@${MARKETPLACE_NAME}"

# Integrity gate: every binary this script deploys must match the SHA-256
# manifest that ships in the same tree (written last by the assembly script).
# A missing manifest or a mismatch refuses the deploy — a tampered or
# half-synced tree must surface loudly, never run.
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum < "$1" | awk '{print $1}'
  else
    shasum -a 256 < "$1" | awk '{print $1}'
  fi
}
verify_binary() {
  CANDIDATE="$1"
  CHECKSUMS_FILE="${CLAUDE_PLUGIN_ROOT}/programs/checksums.sha256"
  if [ ! -f "$CHECKSUMS_FILE" ]; then
    echo "clover-plugin setup.sh: programs/checksums.sha256 is missing — refusing to deploy ${ASSET_NAME}" >&2
    return 1
  fi
  EXPECTED=$(awk -v name="$ASSET_NAME" '{ file=$2; sub(/\r$/, "", file); sub(/^\*/, "", file); if (file == name) print $1 }' "$CHECKSUMS_FILE" | head -1)
  if [ -z "$EXPECTED" ]; then
    echo "clover-plugin setup.sh: ${ASSET_NAME} has no entry in checksums.sha256 — refusing to deploy" >&2
    return 1
  fi
  ACTUAL=$(sha256_of "$CANDIDATE")
  if [ "$EXPECTED" != "$ACTUAL" ]; then
    echo "clover-plugin setup.sh: checksum mismatch for ${ASSET_NAME} (expected ${EXPECTED}, got ${ACTUAL}) — refusing to deploy" >&2
    return 1
  fi
  return 0
}

# Persist plugin options to env.sh so other hook events
# (UserPromptSubmit, PreToolUse) — which do not receive
# CLAUDE_PLUGIN_OPTION_* env vars — can read them via run-hook.sh.
# printf %q quotes values safely for re-sourcing.
#
# Only rewrite env.sh when at least one CLAUDE_PLUGIN_OPTION_* is non-empty.
# This guard is load-bearing for two reasons:
#   1. setup.sh is invoked from run-hook.sh (self-bootstrap path) where
#      CLAUDE_PLUGIN_OPTION_* are not in scope. Without the guard we'd
#      truncate env.sh on every hook fire, clobbering values the user
#      provided via settings.json's `env` block.
#   2. Empty exports inside env.sh override real values inherited from
#      Claude Code's process env, breaking auth.
HAS_OPTIONS="${CLAUDE_PLUGIN_OPTION_CLIENT_ID:-}${CLAUDE_PLUGIN_OPTION_CLIENT_SECRET:-}${CLAUDE_PLUGIN_OPTION_AUTH_URL:-}${CLAUDE_PLUGIN_OPTION_SERVER_URL:-}"
if [ -n "${CLAUDE_PLUGIN_DATA}" ] && [ -n "$HAS_OPTIONS" ]; then
  mkdir -p "${CLAUDE_PLUGIN_DATA}"
  ENV_FILE="${CLAUDE_PLUGIN_DATA}/env.sh"
  {
    [ -n "${CLAUDE_PLUGIN_OPTION_CLIENT_ID:-}" ]     && printf 'export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=%q\n'     "${CLAUDE_PLUGIN_OPTION_CLIENT_ID}"
    [ -n "${CLAUDE_PLUGIN_OPTION_CLIENT_SECRET:-}" ] && printf 'export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=%q\n' "${CLAUDE_PLUGIN_OPTION_CLIENT_SECRET}"
    [ -n "${CLAUDE_PLUGIN_OPTION_AUTH_URL:-}" ]      && printf 'export CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL=%q\n'      "${CLAUDE_PLUGIN_OPTION_AUTH_URL}"
    [ -n "${CLAUDE_PLUGIN_OPTION_SERVER_URL:-}" ]    && printf 'export CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL=%q\n'    "${CLAUDE_PLUGIN_OPTION_SERVER_URL}"
    true
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi
# Make sure CLAUDE_PLUGIN_DATA exists even when no options are supplied,
# so the binary install below has a stable target dir.
[ -n "${CLAUDE_PLUGIN_DATA}" ] && mkdir -p "${CLAUDE_PLUGIN_DATA}"


# Detect platform
OS=$(uname -s | tr '[:upper:]' '[:lower:]')
EXE_SUFFIX=""
case "$OS" in
  darwin*) OS="darwin" ;;
  linux*) OS="linux" ;;
  mingw*|msys*|cygwin*|windows_nt*)
    OS="windows"
    EXE_SUFFIX=".exe"
    ;;
esac
ARCH=$(uname -m)
case "$ARCH" in
  x86_64) ARCH="amd64" ;;
  aarch64|arm64) ARCH="arm64" ;;
esac

BINARY_DIR="${CLAUDE_PLUGIN_DATA:-${CLAUDE_PLUGIN_ROOT}}/bin"
BINARY="$BINARY_DIR/clover-hook${EXE_SUFFIX}"
VERSION_FILE="$BINARY_DIR/.version"
ASSET_NAME="clover-hook-${OS}-${ARCH}${EXE_SUFFIX}"

# Current plugin version, full string — prerelease suffix included, so beta
# trees pin their exact -beta.N build.
PLUGIN_VERSION="$FULL_VERSION"

# A self-updated binary (check-update) runs ahead of the plugin it came from;
# the bundled copy is deployed only when the plugin is the newer of the two.
plugin_is_newer() {
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}
if [ -x "$BINARY" ] && ! plugin_is_newer "$PLUGIN_VERSION" "$(cat "$VERSION_FILE" 2>/dev/null)"; then
  exit 0
fi

mkdir -p "$BINARY_DIR"

# install_verified <src> — every deploy path goes through here. <src> is staged
# beside the live binary, verified and renamed over it, never copied onto it: a
# hook may still be running the old binary, and on macOS arm64 overwriting a
# running executable in place gets every later launch of that file SIGKILLed.
# The rename leaves the running image its own inode, as the binary's
# self-update does. The .clover-update- prefix is the one the self-update
# sweeps when a run is killed here. The version marker is written only after
# the swap, so a refused deploy is retried by the next hook.
STAGED="$BINARY_DIR/.clover-update-$$${EXE_SUFFIX}"
trap 'rm -f "$STAGED"' EXIT
install_verified() {
  if ! { cp "$1" "$STAGED" && verify_binary "$STAGED" && chmod +x "$STAGED"; }; then
    rm -f "$STAGED"
    return 1
  fi
  # Windows refuses to rename over a binary a hook is still running; the old
  # one stays with its version marker, and the next hook retries.
  if ! mv -f "$STAGED" "$BINARY"; then
    rm -f "$STAGED"
    return 1
  fi
  echo "$PLUGIN_VERSION" > "$VERSION_FILE"
}

# Primary path: the bundled binary that ships with the plugin clone.
# This is the only reliable path — it works without gh CLI auth, without
# a working network, and across all org rollout configurations.
BUNDLED="${CLAUDE_PLUGIN_ROOT}/bin/${ASSET_NAME}"
if [ -f "$BUNDLED" ]; then
  install_verified "$BUNDLED" || exit 1
  exit 0
fi

. "${CLAUDE_PLUGIN_ROOT}/claude/scripts/download.sh"
