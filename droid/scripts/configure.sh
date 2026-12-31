#!/usr/bin/env bash
#
# Clover Droid plugin — credential setup.
#
# Droid has no prompted plugin options, so the client id and secret are
# collected here and written to <plugin data dir>/env.sh, which run-hook.sh
# sources.
#
#   droid/scripts/configure.sh <plugin data dir>                 (interactive)
#   CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=… CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=… \
#     droid/scripts/configure.sh <plugin data dir> --from-env
#
# Droid names a plugin's data dir <factory home>/plugins/data/<plugin>-<market>-<hash>,
# which cannot be told from the tree, so it is always passed. The setup notice
# Droid shows on a session without credentials prints the whole command.
#
# The prompts, defaults and file format are Devin's: same four values, same
# env.sh. Both live in the one tree, so this reuses its configure.sh rather
# than keeping a copy.
set -euo pipefail

TREE="$(cd -P "$(dirname "$0")/../.." && pwd -P)"

DATA=""
case "${1:-}" in
  ""|--*) ;;
  *) DATA="$1"; shift ;;
esac
if [ -z "$DATA" ]; then
  echo "usage: configure.sh <plugin data dir> [--from-env]" >&2
  echo "  (start a Droid session without credentials: its first reply gives the command, data dir included)" >&2
  exit 2
fi

echo "Configuring Clover for ${DATA}"
CLOVER_DEVIN_DATA="$DATA" exec bash "${TREE}/devin/scripts/configure.sh" "$@"
