#!/usr/bin/env bash
# setup.sh's last step in the plugin Claude's directory points at, which holds no
# program. scripts/assemble-claude-plugin.sh makes setup.sh end by reading this
# file, so its variables and install_verified are there.
#
# Downloads this machine's program from the release the plugin belongs to, at the
# address Kura's update check reads, or the mirror CLOVER_UPDATE_TREE_URL names, as
# in channel.go. Always in the background: no hook waits for it, and Kura starts
# working once the program is there.

# There from the first download's start, so that the hooks after it don't start more,
# until one succeeds. It holds what went wrong. Every new session tries again.
STARTED="$BINARY_DIR/.download-started"
case "${CLOVER_SETUP_FOR:-setup}" in
  background) ;;
  session-baseline) exit 0 ;; # runs beside setup
  *)
    # Any other hook starts it only when the plugin was switched on mid-session.
    if [ -n "${CLOVER_SETUP_FOR:-}" ] && { [ -x "$BINARY" ] || [ -e "$STARTED" ]; }; then exit 0; fi
    { CLOVER_SETUP_FOR=background bash "$0" </dev/null >/dev/null & } 2>"$STARTED"
    exit 0 ;;
esac
[ "$CHANNEL" != "beta" ] || REPO="clover-security-public/clover-security-marketplace-beta"
TREE_URL="${CLOVER_UPDATE_TREE_URL:-https://raw.githubusercontent.com/${REPO}/v${PLUGIN_VERSION}}"
URL="${TREE_URL%/}/bin/${ASSET_NAME}"
DOWNLOAD="$STAGED.download"
trap 'rm -f "$STAGED" "$DOWNLOAD"' EXIT
curl -fsSL --connect-timeout 5 --max-time 300 "$URL" -o "$DOWNLOAD" || exit 1
# On Windows the old program can't be replaced while a prompt's hook runs it.
TRIES=1
[ "$OS" != windows ] || TRIES=20
until install_verified "$DOWNLOAD"; do
  TRIES=$((TRIES - 1))
  [ "$TRIES" -gt 0 ] || exit 1
  sleep 1
done
rm -f "$STARTED"
exit 0
