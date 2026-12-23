#!/usr/bin/env bash
# try-kura cleanup: removes the two worktrees a run created and their branches
# (try-kura/<run id>/without and /with, local only). --delete-branches also
# removes the try-kura/* or kura-try/* branches a run dir from an older version
# names. Touches nothing else — not the run directory (the report stays
# readable), not any other branch.
#
#   cleanup.sh <run-dir> [--delete-branches]
set -uo pipefail

die() { echo "try-kura cleanup: $*" >&2; exit 1; }

RUN_DIR="" DELETE_BRANCHES=false
for arg in "$@"; do
  case "$arg" in
    --delete-branches) DELETE_BRANCHES=true ;;
    -*) die "unknown option: $arg" ;;
    *) [ -z "$RUN_DIR" ] || die "one run dir only"; RUN_DIR="${arg%/}" ;;
  esac
done
[ -n "$RUN_DIR" ] || die "usage: cleanup.sh <run-dir> [--delete-branches]"
[ -f "$RUN_DIR/meta.json" ] || die "$RUN_DIR has no meta.json — not a try-kura run dir"
command -v python3 >/dev/null 2>&1 || die "python3 is not on PATH"
# Absolute and with symlinks resolved, like the worktree paths it is compared with.
realpath_of() { python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
RUN_DIR_REAL="$(realpath_of "$RUN_DIR")" || die "cannot resolve $RUN_DIR"
# The run id is the run dir's name: its branches are try-kura/<run id>/<run>.
RUN_ID="$(basename "$RUN_DIR_REAL")"

# "<run> <branch> <worktree>" per run, from meta.json.
RUNS="$(python3 -c '
import json, sys
m = json.load(open(sys.argv[1]))
for name in ("without", "with"):
    r = m["runs"][name]
    # "-": no branch (a detached worktree, as older versions made).
    print(name, r.get("branch") or "-", r["worktree"])
' "$RUN_DIR/meta.json")" || die "cannot read $RUN_DIR/meta.json"

# The repository the worktrees belong to: the path run-pair.sh recorded, else
# through a worktree that still exists, else the current directory's.
# .kura-try-repo and kura-try/* branches: run dirs made before the skill was renamed.
REPO="$(cat "$RUN_DIR/.try-kura-repo" 2>/dev/null || cat "$RUN_DIR/.kura-try-repo" 2>/dev/null || true)"
[ -n "$REPO" ] && [ -d "$REPO" ] || REPO=""
[ -n "$REPO" ] || while read -r _ _ wt; do
  if [ -d "$wt" ]; then
    common="$(git -C "$wt" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || continue
    REPO="$(git -C "$common" rev-parse --show-toplevel 2>/dev/null || dirname "$common")"
    [ -d "$REPO" ] && break
    REPO=""
  fi
done <<< "$RUNS"
[ -n "$REPO" ] || REPO="$(git rev-parse --show-toplevel 2>/dev/null)" ||
  die "the worktrees are gone and this is not a git repository; run cleanup.sh from the repository the run used"

STATUS=0
while read -r name branch wt; do
  wt_real="$(realpath_of "$wt")"
  case "$wt_real" in
    "$RUN_DIR_REAL"/worktrees/*) ;;
    *) echo "try-kura cleanup: skipping $name worktree outside the run dir: $wt" >&2; STATUS=1; continue ;;
  esac
  # A folder deleted by hand leaves its registration: removed too, by its own path, never by a repo-wide prune.
  if [ -d "$wt_real" ] || git -C "$REPO" worktree list --porcelain 2>/dev/null | grep -qxF "worktree $wt_real"; then
    git -C "$REPO" worktree remove --force "$wt_real" && echo "removed worktree $wt" ||
      { echo "try-kura cleanup: could not remove $wt" >&2; STATUS=1; }
  fi
  # The run's own branch always goes; an older run dir's try-kura/* or kura-try/* branch only with --delete-branches.
  own=false
  [ -n "$RUN_ID" ] && [ "$branch" = "try-kura/$RUN_ID/$name" ] && own=true
  if [ "$branch" != - ] && { [ "$own" = true ] || [ "$DELETE_BRANCHES" = true ]; }; then
    case "$branch" in
      try-kura/*|kura-try/*) ;;
      *) echo "try-kura cleanup: refusing to delete non-try-kura branch $branch" >&2; STATUS=1; continue ;;
    esac
    if git -C "$REPO" rev-parse --verify -q "refs/heads/$branch" >/dev/null; then
      git -C "$REPO" branch -q -D "$branch" && echo "deleted branch $branch" ||
        { echo "try-kura cleanup: could not delete branch $branch" >&2; STATUS=1; }
    fi
  fi
done <<< "$RUNS"
exit "$STATUS"
