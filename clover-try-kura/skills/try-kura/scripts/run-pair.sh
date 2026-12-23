#!/usr/bin/env bash
# try-kura runner: runs one coding task twice in two fresh git worktrees of the
# current repository — once without Kura intervening (the baseline: the user's
# full Claude Code setup otherwise) and once with Kura — then writes a run
# directory (meta.json, task.md, both stream-json transcripts with the arrival
# time of each line, both diffs, both runs' plan files, each run's lines of
# Kura's log) and builds and opens the before/after report.
#
#   run-pair.sh prepare --task-file <path> --title <t> --source jira|text|suggested
#                       [--key K] [--mode full|plan] [--model M] [--timeout-min N]
#                       [--allow-tool <spec>]... [--no-prompt-cache] [--fresh-plan]
#                       [--user-settings] [--keep-user-memory] [--headless] [--base <rev>] [--no-tests]
#                       [--context-target <json>]   the Clover item the task targets, for the report only
#   run-pair.sh run --run-dir <dir> --which without|with|both [--no-tests]
#   run-pair.sh finish --run-dir <dir> [--which with]   (with: measure and score the Kura run alone, no report)
#   run-pair.sh open-report --run-dir <dir> [--skip-check]   rebuild the report (with outcomes.json) and open it
#   run-pair.sh preflight --run-dir <dir>   does Clover answer Kura? (run also checks before a Kura run)
#   run-pair.sh open-settings --run-dir <dir> --to off|on   Kura's on/off page, in the system browser
#   run-pair.sh [all] <prepare options>      prepare + run both + finish
#   run-pair.sh compete --candidates <json> [--timeout-min N] [--no-tests] [--tried <dir>]...   up to 3 tasks with Kura at once; keeps the busiest (N: limit for them and the baseline together, default 60; --tried: a run dir of the first round, when it found nothing)
#   --no-tests: both runs' prompts say not to run tests and to build at most once (fixed at prepare)
#
# Strategies (prepare decides, prints "strategy: <s>"):
#   per-run-settings  Kura can be switched off for one run with --settings
#                     enabledPlugins, so one call runs both (run --which both):
#                     the baseline, then the Kura run. With --fresh-plan the Kura run comes first
#                     (interactive: one session after the other; headless: both at once).
#   clover-toggle     The organization enforces Kura through managed settings,
#                     which a per-run setting cannot override. The user sets
#                     "When to intervene" to Off in Clover, the baseline runs
#                     (run --which without), the user sets it back On, then the
#                     Kura run (run --which with). Sequential; no enabledPlugins
#                     override is passed.
#
# The Kura run starts from the baseline's original plan (seeding: the first
# version its transcript shows it wrote, seed_plan.py): its prompt carries the
# plan the baseline wrote and tells it to write that plan unchanged first, so
# the only difference between the runs is Kura's review. The Kura run fails
# when the baseline left no plan. prepare --fresh-plan turns this off: each run
# then writes its own plan.
#
# Exit codes: 0 ok, 1 error, 2 usage, 3 invalid comparison (Kura loaded where it
# must not be, or missing where it must be), 4 clover-toggle required (from
# `all` after prepare, or from `run` when the per-run-settings baseline still
# loaded Kura: that run is stopped at once, the worktrees reset and the run dir
# switched to clover-toggle, ready for `run --which without`), 5 Clover did not
# answer Kura's preflight (from `run` before a Kura run, or `preflight`; nothing
# was started or reset).
#
# Run it from inside the repository. Needs bash, git, claude and python3.
#
# Environment overrides:
#   TRY_KURA_APP_URL           Clover app base URL for the Kura coverage link
#   TRY_KURA_REPORT_CMD        report builder executable, given the run dir (default: build_report.py)
#   TRY_KURA_NO_RESULT_EVENT=1 send no result summary to Clover when a run finishes (result_event.py)
#   TRY_KURA_CONSIDERED_CMD    fetcher of Clover's requirement rows, given "fetch <run dir> <data dir>..."
#                              (default: kura_considered.py)
#   TRY_KURA_NO_OPEN=1         do not open the report or the Kura on/off page (open-settings prints its URL)
#   TRY_KURA_PERMISSION_MODE   auto (interactive full) / acceptEdits (headless full) / plan (plan) by default; or default
#   TRY_KURA_TIMEOUT_SEC       per-run timeout in seconds, compete's total one (overrides --timeout-min, except compete's)
#   TRY_KURA_STRATEGY          force per-run-settings or clover-toggle
#   TRY_KURA_HEADLESS=1        same as prepare --headless
#   TRY_KURA_TERMINAL_CMD      opens a session script in a new terminal (default: open_terminal.sh)
#   TRY_KURA_SESSION_START_SEC  seconds before a session that has not started gets its command printed (default 30)
#   TRY_KURA_OPEN_CMD          opens the report (default: open, or xdg-open)
#
# Interactive (the script's default; the skill passes --headless unless asked): each run is a normal `claude` session in its own
# terminal window, in its worktree, started with the task prompt and the same
# settings, tools and permission mode; the user works in it and ends it with
# /exit, and the runner waits for that. Its transcript is the session's own
# (<claude dir>/projects/<dir>/<session id>.jsonl, the id given with
# --session-id), copied to <run>.jsonl. No timeout applies. prepare --headless
# runs `claude -p` instead (probes, automation).
#   TRY_KURA_NO_PROMPT_CACHE=1 same as prepare --no-prompt-cache: both claude -p runs get
#                              DISABLE_PROMPT_CACHING=1 (the second run cannot reuse the
#                              first one's prompt cache; costs ~2-3x)
# By default both runs start without the operator's personal setup:
# --setting-sources project,local keeps their user settings out, and with them
# their hooks, user plugins, personal skills, agents and commands and
# ~/.claude/CLAUDE.md (managed settings, the organization's plugins and Claude
# Code's login still apply). What the runs need from those settings is carried
# into each run's --settings: model, the non-secret provider variables of env
# and Kura's own non-secret plugin options (a secret or a credential helper
# command is never put on a command line; prepare names each one left out). prepare --user-settings loads them whole (--no-user-settings, the
# old opt-out, is accepted and changes nothing). Auto-memory and the user's
# CLAUDE.md are memory: off in both runs unless prepare --keep-user-memory.
# Both runs see the repository's code but none of its agent rule files (every
# CLAUDE.md, CLAUDE.local.md and AGENTS.md; .claude/rules, skills and agents),
# as in most repositories: prepare hides them in both worktrees without them
# reaching any diff, and rules_guard.py (a PreToolUse hook in each run's
# --settings) denies the tool calls that would read them some other way.
#
#   TRY_KURA_MANAGED_SETTINGS  colon-separated managed-settings files to check
#                              (default: the system managed-settings.json files
#                              and their managed-settings.d/*.json)
set -uo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KURA_PLUGIN_NAMES="clover clover-local"
# Denied in both runs whatever the user's settings allow (deny rules win).
# The runs never commit: each run's diff is its worktree against the base commit.
# Environment a new terminal window would not inherit: which provider and
# account Claude Code uses (carried into the session script), and secrets
# (never written to disk; prepare warns instead).
SESSION_ENV_VARS="CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY ANTHROPIC_BASE_URL ANTHROPIC_MODEL AWS_REGION AWS_PROFILE CLOUD_ML_REGION ANTHROPIC_VERTEX_PROJECT_ID ANTHROPIC_FOUNDRY_RESOURCE ANTHROPIC_FOUNDRY_BASE_URL ANTHROPIC_BEDROCK_BASE_URL ANTHROPIC_VERTEX_BASE_URL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_SMALL_FAST_MODEL CLAUDE_CODE_SKIP_BEDROCK_AUTH CLAUDE_CODE_SKIP_VERTEX_AUTH CLAUDE_CODE_SKIP_FOUNDRY_AUTH"
SESSION_SECRET_VARS="ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_AUTH_TOKEN AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_BEARER_TOKEN_BEDROCK ANTHROPIC_FOUNDRY_API_KEY"
DENIED_TOOLS=("Bash(git push:*)" "Bash(gh:*)" "Bash(git remote:*)" "Bash(git add:*)" "Bash(git commit:*)")
# Each run's plans directory, relative to its worktree. Claude Code accepts a
# plansDirectory only inside the project root (an absolute path elsewhere is
# ignored and plans go to ~/.claude/plans), and it must already exist. A
# .gitignore of `*` in .try-kura keeps the plans out of the run's diff.
PLANS_REL=".try-kura/plans"
EXIT_INVALID=3
EXIT_TOGGLE=4
EXIT_BACKEND=5

die() { echo "try-kura: $*" >&2; exit 1; }

# A prepare that stops before meta.json (which cleanup.sh needs) removes the worktrees and branches it made.
# The branches are this run's own: RUN_ID was picked so that neither existed.
# rollback_prepare <repo> <run dir> <run id>: given as arguments, since prepare's locals may be gone when an EXIT trap runs.
rollback_prepare() {
  local r
  for r in without with; do
    [ -d "$2/worktrees/$r" ] && git -C "$1" worktree remove --force "$2/worktrees/$r" >/dev/null 2>&1
    git -C "$1" branch -q -D "try-kura/$3/$r" >/dev/null 2>&1
  done
  return 0
}
warn() { echo "try-kura: warning: $*" >&2; }
# need_value <flag> <args after it>... — exits with usage when the flag has no value.
need_value() {
  [ $# -ge 2 ] || { echo "try-kura: $1 needs a value" >&2; exit 2; }
}
NO_TESTS_LINE="Don't run tests or test suites. Build at most once, only to check the code compiles."

usage() {
  sed -n '8,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# --- prepare ------------------------------------------------------------------------
prepare() {
  local TASK_FILE="" TITLE="" SOURCE="" KEY="" MODE="full" MODEL="" TIMEOUT_MIN="" PROMPT_CACHING=true SEED_PLAN=true USER_SETTINGS=false HEADLESS=false BASE_REF="" REPO_RULES=hidden USER_MEMORY=hidden CONTEXT_TARGET="" NO_TESTS=false
  local EXTRA_TOOLS=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --task-file) need_value "$@"; TASK_FILE="${2:-}"; shift 2 ;;
      --title) need_value "$@"; TITLE="${2:-}"; shift 2 ;;
      --source) need_value "$@"; SOURCE="${2:-}"; shift 2 ;;
      --key) need_value "$@"; KEY="${2:-}"; shift 2 ;;
      --mode) need_value "$@"; MODE="${2:-}"; shift 2 ;;
      --model) need_value "$@"; MODEL="${2:-}"; shift 2 ;;
      --timeout-min) need_value "$@"; TIMEOUT_MIN="${2:-}"; shift 2 ;;
      --allow-tool) need_value "$@"; EXTRA_TOOLS+=("${2:-}"); shift 2 ;;
      --no-prompt-cache) PROMPT_CACHING=false; shift ;;
      --fresh-plan) SEED_PLAN=false; shift ;;
      --user-settings) USER_SETTINGS=true; shift ;;
      --no-user-settings) shift ;; # the default; kept so older instructions still work
      --keep-user-memory) USER_MEMORY=kept; shift ;;
      --context-target) need_value "$@"; CONTEXT_TARGET="${2:-}"; shift 2 ;;
      --headless) HEADLESS=true; shift ;;
      --no-tests) NO_TESTS=true; shift ;;
      --base) need_value "$@"; BASE_REF="${2:-}"; [ -n "$BASE_REF" ] || die "--base needs a commit"; shift 2 ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  [ -n "$TASK_FILE" ] || die "--task-file is required"
  [ -s "$TASK_FILE" ] || die "task file '$TASK_FILE' is missing or empty"
  [ -n "$TITLE" ] || die "--title is required"
  # The Clover context item the task was picked to touch: {"item", "source", "priority", "why"}. It stays in
  # the run's private state (rules_guard denies it to both runs) and reaches only the report.
  if [ -n "$CONTEXT_TARGET" ]; then
    python3 - "$CONTEXT_TARGET" <<'PY' || die "--context-target must be a JSON object with non-empty \"item\" and \"source\" strings"
import json, sys
t = json.load(open(sys.argv[1], encoding="utf-8"))
ok = isinstance(t, dict) and all(isinstance(t.get(k), str) and t[k].strip() for k in ("item", "source"))
sys.exit(0 if ok else 1)
PY
  fi
  case "$SOURCE" in jira|text|suggested) ;; *) die "--source must be jira, text or suggested" ;; esac
  case "$MODE" in full|plan) ;; *) die "--mode must be full or plan" ;; esac
  if [ -n "$TIMEOUT_MIN" ]; then
    case "$TIMEOUT_MIN" in ''|*[!0-9]*|0) die "--timeout-min must be a positive whole number" ;; esac
  elif [ "$MODE" = full ]; then
    TIMEOUT_MIN=30
  else
    TIMEOUT_MIN=5
  fi
  local TIMEOUT_SEC="${TRY_KURA_TIMEOUT_SEC:-$((TIMEOUT_MIN * 60))}"
  [ "${TRY_KURA_NO_PROMPT_CACHE:-0}" = 1 ] && PROMPT_CACHING=false
  [ "${TRY_KURA_HEADLESS:-0}" = 1 ] && HEADLESS=true
  local INTERACTIVE=true
  [ "$HEADLESS" = true ] && INTERACTIVE=false

  # Headless (`claude -p`) has no ExitPlanMode: it is disabled for the session,
  # even in plan mode. So the plan is a Markdown file the agent writes into its
  # plans directory, which Kura's PreToolUse Write gate reviews (it sends every
  # .md write to the backend, wherever it lives) and may deny with security
  # requirements. Full mode runs in acceptEdits and is told to write
  # .try-kura/plans/plan.md first, then implement and commit; plan mode runs in
  # plan mode, where the only file the agent may write is its plan file (in the
  # plans directory), so nothing else can change. An interactive full run starts
  # in auto mode, like the user's own sessions; the deny rules (DENIED_TOOLS)
  # still win over it. A mode the user set (TRY_KURA_PERMISSION_MODE) wins.
  local PERMISSION_MODE
  if [ -n "${TRY_KURA_PERMISSION_MODE:-}" ]; then
    PERMISSION_MODE="$TRY_KURA_PERMISSION_MODE"
  elif [ "$MODE" = full ] && [ "$INTERACTIVE" = true ]; then
    PERMISSION_MODE=auto
  elif [ "$MODE" = full ]; then
    PERMISSION_MODE=acceptEdits
  else
    PERMISSION_MODE=plan
  fi
  case "$PERMISSION_MODE" in plan|acceptEdits|auto|default) ;; *) die "TRY_KURA_PERMISSION_MODE must be plan, acceptEdits, auto or default" ;; esac

  # --- preflight ----------------------------------------------------------------
  local cmd
  for cmd in git claude python3; do
    command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' is not on PATH"
  done
  local TOPLEVEL BASE_COMMIT BASE_BRANCH BASE_UNPUSHED=false ORIGIN_HEAD=true
  TOPLEVEL="$(git rev-parse --show-toplevel 2>/dev/null)" || die "run this from inside a git repository (git work tree)"
  [ "$(git -C "$TOPLEVEL" rev-parse --is-inside-work-tree 2>/dev/null)" = true ] || die "run this from inside a git work tree"
  git -C "$TOPLEVEL" rev-parse --verify -q HEAD >/dev/null || die "the repository has no commits yet"
  # The base: origin/HEAD after a fetch, unless the user named one. Kura's code
  # review diffs against the merge-base with the remote's HEAD, so a base with
  # local, unpushed commits puts them in every diff it reviews (a large one fails open).
  if [ -z "$BASE_REF" ]; then
    if git -C "$TOPLEVEL" remote get-url origin >/dev/null 2>&1; then
      GIT_TERMINAL_PROMPT=0 git -C "$TOPLEVEL" fetch -q origin >/dev/null 2>&1 ||
        warn "could not fetch origin; the runs start from the last fetched origin/HEAD"
      # A remote can change its default branch and keep the old one: refresh origin/HEAD, never trust a stale one.
      GIT_TERMINAL_PROMPT=0 git -C "$TOPLEVEL" remote set-head origin --auto >/dev/null 2>&1 || true
    fi
  fi
  # Kura's code review needs the symbolic origin/HEAD (its diff base; without it,
  # it skips as no_origin_head). When the remote's default branch cannot be
  # asked, take origin/main or origin/master, as `git clone` would have.
  # A symbolic origin/HEAD naming a deleted branch is no base either.
  if ! git -C "$TOPLEVEL" symbolic-ref -q refs/remotes/origin/HEAD >/dev/null 2>&1 ||
    ! git -C "$TOPLEVEL" rev-parse --verify -q "refs/remotes/origin/HEAD^{commit}" >/dev/null 2>&1; then
    local fallback=""
    for fallback in main master ""; do
      [ -n "$fallback" ] && git -C "$TOPLEVEL" rev-parse --verify -q "refs/remotes/origin/$fallback^{commit}" >/dev/null && break
    done
    if [ -n "$fallback" ] && git -C "$TOPLEVEL" remote set-head origin "$fallback" >/dev/null 2>&1; then
      warn "origin/HEAD was not set and the remote's default branch could not be asked; set it to origin/$fallback (git remote set-head origin $fallback), which Kura's code review diffs against"
    else
      ORIGIN_HEAD=false
      [ "$MODE" = full ] &&
        warn "the repository has no origin/HEAD (nor origin/main or origin/master): Kura's code review diffs against it, so it will skip reviewing the code and the comparison covers its plan review only. Set it with 'git remote set-head origin <default branch>' and prepare again"
    fi
  fi
  if [ -z "$BASE_REF" ]; then
    if git -C "$TOPLEVEL" rev-parse --verify -q "origin/HEAD^{commit}" >/dev/null; then
      BASE_REF=origin/HEAD
    else
      warn "the repository has no origin/HEAD; the runs start from your HEAD instead"
      BASE_REF=HEAD
    fi
  fi
  BASE_COMMIT="$(git -C "$TOPLEVEL" rev-parse --verify -q "$BASE_REF^{commit}")" || die "--base $BASE_REF is not a commit in this repository"
  if [ "$BASE_REF" = HEAD ]; then
    BASE_BRANCH="$(git -C "$TOPLEVEL" symbolic-ref --short -q HEAD || true)"
  else
    BASE_BRANCH="$(git -C "$TOPLEVEL" rev-parse --abbrev-ref -q "$BASE_REF" 2>/dev/null || true)"
    [ "$BASE_BRANCH" = HEAD ] && BASE_BRANCH=""
  fi
  if [ -z "$(git -C "$TOPLEVEL" for-each-ref --contains "$BASE_COMMIT" --count=1 refs/remotes 2>/dev/null)" ]; then
    BASE_UNPUSHED=true
    warn "the base $BASE_REF ($(git -C "$TOPLEVEL" rev-parse --short "$BASE_COMMIT")) has commits not on any remote: Kura's code review diffs against the remote's default branch, so it reviews those commits too and may fail open on a large diff. Push them, or run without --base to start from origin/HEAD"
  fi
  # The runner owns ${PLANS_REL%%/*}/ in each worktree: it writes its .gitignore and
  # removes it on a reset, which would delete files the base commit tracks there.
  if [ -n "$(git -C "$TOPLEVEL" ls-tree -r --name-only "$BASE_COMMIT" -- "${PLANS_REL%%/*}" 2>/dev/null)" ]; then
    die "the base commit tracks files under ${PLANS_REL%%/*}/, which the runner uses for each run's plans; move them or run from a commit without them"
  fi
  if [ -n "$(git -C "$TOPLEVEL" status --porcelain 2>/dev/null)" ]; then
    warn "the repository has uncommitted changes; both runs start from $BASE_REF ($(git -C "$TOPLEVEL" rev-parse --short "$BASE_COMMIT")) and will not include them"
  fi

  local AUTH
  AUTH="$(claude auth status 2>/dev/null || true)"
  if [ -z "${ANTHROPIC_API_KEY:-}${CLAUDE_CODE_OAUTH_TOKEN:-}${CLAUDE_CODE_USE_BEDROCK:-}${CLAUDE_CODE_USE_VERTEX:-}" ] &&
    printf '%s' "$AUTH" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("loggedIn") is False and d.get("authMethod") == "none" else 1)' 2>/dev/null; then
    warn "'claude auth status' reports no login; the runs will fail unless Claude Code authenticates another way (run 'claude auth login')"
  fi

  local CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
  local PLUGIN_LIST
  PLUGIN_LIST="$(claude plugin list --json 2>/dev/null || true)"
  local MANAGED_FILES="${TRY_KURA_MANAGED_SETTINGS-}"
  if [ -z "${TRY_KURA_MANAGED_SETTINGS+set}" ]; then
    MANAGED_FILES="/Library/Application Support/ClaudeCode/managed-settings.json:/etc/claude-code/managed-settings.json"
  fi

  # Prints "installed <id>", "enabled <id>" and "managed <id> <source>" lines for
  # every Kura plugin id. Primary source: `claude plugin list --json` (run here,
  # so project settings count); a Kura entry with scope "managed" is enabled by
  # the organization. Fallback for a CLI without --json: the enabledPlugins of
  # the settings files and the install registry. Managed sources are always
  # read too — remote managed settings (<claude dir>/remote-settings.json, what
  # an org pushes from claude.ai) and the managed-settings.json files with
  # their managed-settings.d drop-ins — and only their enabledPlugins key.
  local KURA_IDS
  KURA_IDS="$(
    PLUGIN_LIST="$PLUGIN_LIST" MANAGED_FILES="$MANAGED_FILES" python3 - "$TOPLEVEL" "$CLAUDE_DIR" "$KURA_PLUGIN_NAMES" "$SKILL_DIR/scripts" <<'PY'
import json, os, sys

toplevel, claude_dir, names = sys.argv[1], sys.argv[2], sys.argv[3].split()
sys.path.insert(0, sys.argv[4])
from hook_sources import managed_settings_files
is_kura = lambda pid: isinstance(pid, str) and pid.split("@")[0] in names
installed, enabled, managed = set(), set(), {}

def enabled_plugins(path):
    try:
        with open(path) as f:
            d = json.load(f)
    except Exception:
        return {}
    ep = d.get("enabledPlugins") if isinstance(d, dict) else None
    return ep if isinstance(ep, dict) else {}

managed_files = managed_settings_files(claude_dir, [p for p in os.environ.get("MANAGED_FILES", "").split(":") if p])
managed_state = {}
for path in managed_files:
    for pid, on in enabled_plugins(path).items():
        if is_kura(pid):
            managed_state[pid] = (bool(on), path)
for pid, (on, path) in managed_state.items():
    installed.add(pid)
    if on:
        enabled.add(pid)
        managed[pid] = path

entries = None
try:
    entries = json.loads(os.environ.get("PLUGIN_LIST", ""))
except Exception:
    pass

if isinstance(entries, list):
    for e in entries:
        if not isinstance(e, dict) or not is_kura(e.get("id")):
            continue
        installed.add(e["id"])
        if e.get("enabled") or e.get("projectEnabled"):
            enabled.add(e["id"])
            if e.get("scope") == "managed":
                managed.setdefault(e["id"], "claude plugin list (managed scope)")
else:
    state = {}
    # lowest precedence first: user, project, local
    for path in (
        os.path.join(claude_dir, "settings.json"),
        os.path.join(toplevel, ".claude", "settings.json"),
        os.path.join(toplevel, ".claude", "settings.local.json"),
    ):
        for pid, on in enabled_plugins(path).items():
            if is_kura(pid) and pid not in managed_state:
                state[pid] = bool(on)
    try:
        with open(os.path.join(claude_dir, "plugins", "installed_plugins.json")) as f:
            registry = json.load(f)
    except Exception:
        registry = {}
    installed.update(p for p in (registry.get("plugins") or {}) if is_kura(p))
    installed.update(state)
    enabled.update(p for p, on in state.items() if on)

for pid in sorted(installed):
    print("installed", pid)
for pid in sorted(enabled):
    print("enabled", pid)
for pid in sorted(managed):
    print("managed", pid, managed[pid])
PY
  )"
  local INSTALLED_IDS ENABLED_IDS
  INSTALLED_IDS=($(printf '%s\n' "$KURA_IDS" | awk '$1 == "installed" { print $2 }'))
  ENABLED_IDS=($(printf '%s\n' "$KURA_IDS" | awk '$1 == "enabled" { print $2 }'))
  [ "${#INSTALLED_IDS[@]}" -gt 0 ] || die "Kura is not installed for Claude Code (no 'clover' or 'clover-local' plugin in 'claude plugin list'). Install Kura, then run /clover-try-kura:try-kura again."
  [ "${#ENABLED_IDS[@]}" -gt 0 ] || die "Kura is installed (${INSTALLED_IDS[*]}) but not enabled for this repository. Enable it with 'claude plugin enable <id>' and run /clover-try-kura:try-kura again."

  # The id meta.json names: the public install first, then beta, then local.
  local KURA_PLUGIN_ID
  KURA_PLUGIN_ID="$(printf '%s\n' "${ENABLED_IDS[@]}" | awk '
    /^clover@clover-security$/ { print 0, $0; next }
    /^clover@clover-security-beta$/ { print 1, $0; next }
    /^clover@/ { print 2, $0; next }
    { print 3, $0 }' | sort | head -1 | cut -d' ' -f2)"

  # --- strategy -------------------------------------------------------------------
  local MANAGED_LINE STRATEGY STRATEGY_REASON
  MANAGED_LINE="$(printf '%s\n' "$KURA_IDS" | awk '$1 == "managed" { print; exit }')"
  if [ -n "$MANAGED_LINE" ]; then
    STRATEGY=clover-toggle
    STRATEGY_REASON="your organization enables Kura ($(printf '%s' "$MANAGED_LINE" | awk '{ print $2 }')) through managed settings ($(printf '%s' "$MANAGED_LINE" | cut -d' ' -f3-)), which a per-run setting cannot override"
  else
    STRATEGY=per-run-settings
    STRATEGY_REASON="Kura is enabled from user or project settings, so it can be switched off for the baseline run alone"
  fi
  case "${TRY_KURA_STRATEGY:-}" in
    '') ;;
    per-run-settings|clover-toggle) STRATEGY="$TRY_KURA_STRATEGY"; STRATEGY_REASON="forced by TRY_KURA_STRATEGY" ;;
    *) die "TRY_KURA_STRATEGY must be per-run-settings or clover-toggle" ;;
  esac

  # --- settings URL -------------------------------------------------------------
  # The Kura plugin's server_url user config is the Clover API host. Claude Code
  # keeps plugin user config in settings.json under pluginConfigs.<id>.options;
  # the plugin's setup.sh also copies it into
  # <claude dir>/plugins/data/<id, @ -> ->/env.sh as CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL.
  # Clover's app host for each API host: api.cloversec.io -> app.cloversec.io,
  # api-uk -> eu.app, api-<tenant> -> app-<tenant>.
  local SETTINGS_URL
  SETTINGS_URL="$(
    TRY_KURA_APP_URL="${TRY_KURA_APP_URL:-}" MANAGED_FILES="$MANAGED_FILES" \
      python3 - "$TOPLEVEL" "$CLAUDE_DIR" "$KURA_PLUGIN_ID" <<'PY'
import glob, json, os, re, shlex, sys
from urllib.parse import urlparse

toplevel, claude_dir, pid = sys.argv[1:4]
# The page where a user switches Kura off and on for themselves: Agentic development > Coding agents > Coverage.
SUFFIX = "/agentic-development/coding-agents?tab=coverage"

def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def managed_files():
    """Managed settings, highest first: remote settings, then each managed file's drop-ins (the last
    wins) ahead of the file itself, the same files hook_sources.py and the plugin-id lookup read."""
    files = [os.path.join(claude_dir, "remote-settings.json")]
    for path in (p for p in os.environ.get("MANAGED_FILES", "").split(":") if p):
        files += sorted(glob.glob(os.path.join(os.path.dirname(path), "managed-settings.d", "*.json")), reverse=True)
        files.append(path)
    return files

def server_url():
    """The server URL Kura's hooks use: the plugin option (setup.sh writes it to env.sh at session start)
    from the highest settings scope, then env.sh, then the environment the hooks inherit."""
    for path in managed_files() + [
        os.path.join(toplevel, ".claude", "settings.local.json"),
        os.path.join(toplevel, ".claude", "settings.json"),
        os.path.join(claude_dir, "settings.json"),
    ]:
        d = load(path) or {}
        d = d if isinstance(d, dict) else {}
        url = (((d.get("pluginConfigs") or {}).get(pid) or {}).get("options") or {}).get("server_url")
        if url:
            return url
    env_sh = os.path.join(claude_dir, "plugins", "data", re.sub(r"[^A-Za-z0-9_.-]", "-", pid), "env.sh")
    try:
        for line in open(env_sh):
            m = re.match(r"\s*(?:export\s+)?CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL=(.*)$", line.strip())
            if m:
                parts = shlex.split(m.group(1))
                if parts:
                    return parts[0]
    except OSError:
        pass
    for name in ("CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL", "CAS_CLOVER_PLUGIN_SERVER_URL"):
        value = os.environ.get(name, "").strip()
        if value and not value.startswith("secret:"):
            return value
    return None

def app_base(api):
    u = urlparse(api if "://" in api else "https://" + api)
    host = (u.hostname or "").lower()
    special = {"api.cloversec.io": "app.cloversec.io", "api-uk.cloversec.io": "eu.app.cloversec.io"}
    if host in special:
        return "https://" + special[host]
    if host.startswith("api-") and host.endswith(".cloversec.io"):
        return "https://app-" + host[len("api-"):]
    if host.startswith("api."):
        return "https://app." + host[len("api."):]
    return None

override = os.environ.get("TRY_KURA_APP_URL", "").strip()
base = override.rstrip("/") if override else None
if not base:
    api = server_url()
    base = app_base(api) if api else None
print(base + SUFFIX if base else "")
PY
  )"

  # --- run directory and worktrees ----------------------------------------------
  local TS RUNS_ROOT RUN_ID n r
  TS="$(date -u +%Y%m%d-%H%M%S)"
  RUNS_ROOT="${TMPDIR:-/tmp}"
  RUNS_ROOT="${RUNS_ROOT%/}/try-kura"
  # The run data (task, transcripts, diffs, a copy of settings.local.json) is
  # the operator's alone, even when TMPDIR falls back to a shared /tmp: the runs
  # root and every run dir are owner-only, created under umask 077, and a runs
  # root someone else owns or that is a symlink is refused.
  local OLD_UMASK
  OLD_UMASK="$(umask)"
  umask 077
  [ -L "$RUNS_ROOT" ] && die "$RUNS_ROOT is a symlink; remove it or set TMPDIR to a private directory"
  mkdir -p "$RUNS_ROOT" || die "cannot create $RUNS_ROOT"
  [ -O "$RUNS_ROOT" ] && [ ! -L "$RUNS_ROOT" ] || die "$RUNS_ROOT is not owned by you; set TMPDIR to a private directory"
  chmod 700 "$RUNS_ROOT" || die "cannot make $RUNS_ROOT owner-only"
  # Absolute, so the run dir still resolves after the cd into a worktree.
  RUNS_ROOT="$(cd "$RUNS_ROOT" && pwd)" || die "cannot resolve $RUNS_ROOT"
  RUN_ID="$TS"
  n=1
  # Each run gets its own branch, try-kura/<run id>/<run>: a run id whose branch name is taken is never used,
  # so an existing branch is never reused or moved.
  while [ -e "$RUNS_ROOT/$RUN_ID" ] ||
    git -C "$TOPLEVEL" show-ref --verify -q "refs/heads/try-kura/$RUN_ID/without" ||
    git -C "$TOPLEVEL" show-ref --verify -q "refs/heads/try-kura/$RUN_ID/with"; do
    n=$((n + 1))
    RUN_ID="$TS-$n"
  done
  RUN_DIR="$RUNS_ROOT/$RUN_ID"
  STATE="$RUN_DIR/.runner"
  mkdir -m 700 "$RUN_DIR" && mkdir -p "$RUN_DIR/worktrees" "$STATE" || die "cannot create $RUN_DIR"
  umask "$OLD_UMASK"
  printf '%s\n' "$TOPLEVEL" > "$RUN_DIR/.try-kura-repo" # for cleanup.sh
  if [ -n "$CONTEXT_TARGET" ]; then
    (umask 077 && cp "$CONTEXT_TARGET" "$STATE/kura-target.json") || die "cannot keep the --context-target file"
  fi

  # shellcheck disable=SC2064 # expanded now, on purpose
  trap "rollback_prepare $(printf '%q ' "$TOPLEVEL" "$RUN_DIR" "$RUN_ID")" EXIT
  for r in without with; do
    # A branch of its own, local and tracking nothing: Clover finds a session's coding plan by repository
    # and branch, so a detached worktree left implementation review without the plan, and a shared
    # branch would match one run's plan to the other's review. Never pushed (pushing is denied).
    git -C "$TOPLEVEL" worktree add -q --no-track -b "try-kura/$RUN_ID/$r" "$RUN_DIR/worktrees/$r" "$BASE_COMMIT" \
      >"$STATE/$r.worktree.log" 2>&1 ||
      die "git worktree add failed for the $r run: $(cat "$STATE/$r.worktree.log")"
    printf '%s\n' "try-kura/$RUN_ID/$r" > "$STATE/$r.branch"
    make_plans_dir "$RUN_DIR/worktrees/$r"
    copy_local_settings "$TOPLEVEL" "$RUN_DIR/worktrees/$r"
    hide_repo_rules "$RUN_DIR/worktrees/$r"
  done

  # Which hook events each loaded source registers (meta.hookSources): Claude
  # Code's hook events do not name the plugin, so the report times a hook as
  # Kura's when only Kura registers it. Read from the settings the runs load:
  # the worktree's (the checkout's uncommitted edits stay out), and no user
  # settings or user plugins unless --user-settings.
  local SETTING_SOURCES=user,project,local
  [ "$USER_SETTINGS" = false ] && SETTING_SOURCES=project,local
  PLUGIN_LIST="$PLUGIN_LIST" MANAGED_FILES="$MANAGED_FILES" SETTING_SOURCES="$SETTING_SOURCES" \
    python3 "$SKILL_DIR/scripts/hook_sources.py" "$STATE/hook-sources.json" "$RUN_DIR/worktrees/without" "$CLAUDE_DIR" "${ENABLED_IDS[@]}" &&
    # The rule guard each run's --settings adds (settings_json) runs on every tool call, beside Kura's hooks.
    python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    sources = json.load(f)
sources.append({"source": "settings:try-kura", "event": "PreToolUse", "matcher": "*"})
with open(sys.argv[1], "w") as f:
    json.dump(sources, f, indent=2)
' "$STATE/hook-sources.json" ||
    warn "could not list the hooks each plugin registers; the report will not split hook time by plugin"

  # --- prompt -------------------------------------------------------------------
  local HEADING="$TITLE"
  [ -n "$KEY" ] && HEADING="$KEY: $TITLE"
  {
    printf '# Task: %s\n\n%s\n\n' "$HEADING" "$(cat "$TASK_FILE")"
    # In the task section, before "How to work", so the seeded Kura prompt (seed_plan.py) carries it too:
    # both runs get the same line.
    [ "$NO_TESTS" = true ] && printf '%s\n\n' "$NO_TESTS_LINE"
    printf '## How to work\n\n'
    if [ "$MODE" = full ]; then
      cat <<EOF
You are working unattended: nobody will answer questions, so make reasonable assumptions and state them in the plan.

1. Plan first. Explore the code as needed, then write a concrete implementation plan as Markdown to \`$PLANS_REL/plan.md\` with the Write tool, before you change any other file. If writing the plan is denied with security requirements or feedback, revise the plan to address them and write it again until it is accepted.
2. Implement the accepted plan fully. Follow any requirements or feedback you receive while implementing, including after you think you are done.
3. Do not commit: leave all your changes in the working tree, where they are compared.

Work only inside this repository. Never push, never commit, never open a pull request, and never create or switch branches.
EOF
    else
      cat <<EOF
You are working unattended: nobody will answer questions, so make reasonable assumptions and state them in the plan.

Produce only an implementation plan. Explore the code as needed, then write a concrete implementation plan as Markdown to your plan file (plan mode names it; it is in \`$PLANS_REL/\`) with the Write tool. If writing the plan is denied with security requirements or feedback, revise the plan to address them and write it again until it is accepted. Do not edit any other file, do not implement anything, and do not commit. Stop as soon as the plan is written and accepted.

Never push and never open a pull request.
EOF
    fi
  } > "$RUN_DIR/task.md"

  # --- claude arguments ---------------------------------------------------------
  # Restricted tools only: never --dangerously-skip-permissions or bypassPermissions.
  # A tool outside this list is denied (there is no one to ask in -p mode).
  local TOOLS=(Read Glob Grep)
  [ "$MODE" = full ] && TOOLS+=(Edit Write MultiEdit NotebookEdit)
  TOOLS+=(TodoWrite "Bash(git status:*)" "Bash(git diff:*)" "Bash(git log:*)")
  # The repository's own build and test commands (build_tools.py, never plain
  # Bash), so a full run never stalls on a permission prompt to build or test.
  local BUILD_TOOLS=() spec
  if [ "$MODE" = full ]; then
    while IFS= read -r spec; do
      [ -n "$spec" ] && BUILD_TOOLS+=("$spec")
    done < <(git -C "$TOPLEVEL" ls-tree -r --name-only "$BASE_COMMIT" 2>/dev/null | python3 "$SKILL_DIR/scripts/build_tools.py" 2>/dev/null)
  fi
  for spec in ${EXTRA_TOOLS[@]+"${EXTRA_TOOLS[@]}"} ${BUILD_TOOLS[@]+"${BUILD_TOOLS[@]}"}; do
    printf '%s\n' "${TOOLS[@]}" | grep -qxF -- "$spec" || TOOLS+=("$spec")
  done
  # --allowedTools only pre-approves: the user's own allow rules still apply in
  # both runs. These deny rules (run_one, --disallowedTools) win over any allow
  # rule. They cover git and gh only: another tool the user allows (a GitHub MCP
  # server) is not denied, which the prompt's "Never push" has to cover.

  local CONFIG_ARGS=(
    runDir "$RUN_DIR" runId "$RUN_ID" toplevel "$TOPLEVEL" baseCommit "$BASE_COMMIT" baseBranch "$BASE_BRANCH"
    baseRef "$BASE_REF" baseUnpushed "$BASE_UNPUSHED" originHead "$ORIGIN_HEAD"
    mode "$MODE" title "$TITLE" source "$SOURCE" key "$KEY" model "$MODEL" timeoutSec "$TIMEOUT_SEC"
    permissionMode "$PERMISSION_MODE" strategy "$STRATEGY" strategyReason "$STRATEGY_REASON"
    kuraPluginId "$KURA_PLUGIN_ID" settingsUrl "$SETTINGS_URL" promptCaching "$PROMPT_CACHING" seedPlan "$SEED_PLAN"
    userSettings "$USER_SETTINGS" interactive "$INTERACTIVE" repoRules "$REPO_RULES" userMemory "$USER_MEMORY"
    noTests "$NO_TESTS"
  )
  python3 - "$STATE/config.json" "${#TOOLS[@]}" "${TOOLS[@]}" "${#INSTALLED_IDS[@]}" "${INSTALLED_IDS[@]}" \
    "${#ENABLED_IDS[@]}" "${ENABLED_IDS[@]}" "${CONFIG_ARGS[@]}" <<'PY' || die "could not write the run config"
import json, sys
args = sys.argv[2:]
def take_list():
    global args
    n = int(args[0])
    out, args = args[1:1 + n], args[1 + n:]
    return out
cfg = {"tools": take_list(), "installedIds": take_list(), "enabledIds": take_list()}
for k, v in zip(args[0::2], args[1::2]):
    cfg[k] = v
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PY
  write_meta || die "could not write meta.json"
  trap - EXIT
  # A secret in the user settings the runs leave out is never carried (it would show on a command line).
  if [ "$USER_SETTINGS" = false ]; then
    carried_settings > "$STATE/carried-settings.json" 2>/dev/null || echo '{}' > "$STATE/carried-settings.json"
    carried_settings --warn
  fi

  echo "try-kura: prepared '$TITLE' ($MODE mode, $([ "$INTERACTIVE" = true ] && echo interactive || echo headless))" >&2
  echo "run dir: $RUN_DIR"
  echo "strategy: $STRATEGY"
  echo "strategy reason: $STRATEGY_REASON"
  echo "settings: ${SETTINGS_URL:-unknown}"
  echo "build tools: ${BUILD_TOOLS[*]:-none}"
  echo "kura plugin: $KURA_PLUGIN_ID"
}

# make_plans_dir <worktree> — an empty plans directory git ignores.
make_plans_dir() {
  mkdir -p "$1/$PLANS_REL" && printf '*\n' > "$1/${PLANS_REL%%/*}/.gitignore" ||
    die "cannot create the plans directory in $1"
}

# copy_local_settings <toplevel> <worktree> — the user's .claude/settings.local.json
# (their local permissions, hooks and plugin choices) into the worktree, so the
# run has their setup, when the base commit does not track it (a tracked one is
# already in the checkout). Only when git ignores it there; finish leaves a
# copied one out of the run's diff, and the marker
# .runner/<run>.localSettingsCopied tells it so. The run's --settings layer outranks local settings, so the
# per-run enabledPlugins and plansDirectory still apply.
copy_local_settings() {
  local rel=".claude/settings.local.json"
  [ -f "$1/$rel" ] || return 0
  git -C "$2" ls-files --error-unmatch -- "$rel" >/dev/null 2>&1 && return 0
  if ! git -C "$2" check-ignore -q -- "$rel" 2>/dev/null; then
    warn "$1/$rel is not git-ignored, so it was not copied into the $(basename "$2") worktree (it would land in the run's diff); the run goes without it"
    return 0
  fi
  if mkdir -p "$2/.claude" && cp -p "$1/$rel" "$2/$rel"; then
    : > "$STATE/$(basename "$2").localSettingsCopied"
  else
    warn "could not copy $rel into the $(basename "$2") worktree; the run goes without it"
  fi
}

# hide_repo_rules <worktree> — run by every prepare: deletes the agent rule
# files the base tracks (every CLAUDE.md, CLAUDE.local.md and AGENTS.md, and
# .claude/rules, .claude/skills and .claude/agents at any depth) from the
# worktree, so the run sees a repository without agent rules, as most are.
# .claude/settings*.json stay: the plugins and hooks need them. Each file is
# marked skip-worktree first, so git status, git diff, the run's diff (finish)
# and Kura's code review (git diff-index against the merge-base) all see it as
# unchanged, and the deletion never lands in a diff. The bit survives the reset
# of a rerun; reset_run hides again anyway.
hide_repo_rules() {
  local wt="$1" files=() f
  while IFS= read -r -d '' f; do files+=("$f"); done < <(git -C "$wt" ls-files -z -- \
    ':(glob)**/CLAUDE.md' ':(glob)**/CLAUDE.local.md' ':(glob)**/AGENTS.md' \
    ':(glob)**/.claude/rules/**' ':(glob)**/.claude/skills/**' ':(glob)**/.claude/agents/**')
  [ ${#files[@]} -gt 0 ] || return 0
  printf '%s\0' "${files[@]}" | git -C "$wt" update-index -z --skip-worktree --stdin ||
    die "could not hide the agent rule files in the $(basename "$wt") worktree"
  printf '%s\0' "${files[@]}" | (cd "$wt" && xargs -0 rm -f --) ||
    die "could not delete the agent rule files in the $(basename "$wt") worktree"
  find "$wt" -depth -type d -empty \( -path '*/.claude/rules*' -o -path '*/.claude/skills*' -o -path '*/.claude/agents*' \) \
    -not -path '*/.git/*' -delete 2>/dev/null
  [ -z "$(git -C "$wt" status --porcelain -- "${files[@]/#/:(literal)}")" ] ||
    die "the agent rule files hidden in the $(basename "$wt") worktree still show in git status"
}

# --- shared state -------------------------------------------------------------------
# load_config <run dir> — sets RUN_DIR, STATE and the config as shell variables.
load_config() {
  RUN_DIR="${1%/}"
  [ -n "$RUN_DIR" ] || die "--run-dir is required"
  # Absolute: run_one cds into a worktree before it writes into the run dir.
  [ -d "$RUN_DIR" ] && RUN_DIR="$(cd "$RUN_DIR" && pwd)"
  STATE="$RUN_DIR/.runner"
  [ -f "$STATE/config.json" ] || die "$RUN_DIR is not a prepared try-kura run dir (no .runner/config.json); run 'run-pair.sh prepare' first"
  eval "$(python3 - "$STATE/config.json" <<'PY'
import json, shlex, sys
cfg = json.load(open(sys.argv[1]))
names = {"tools": "TOOLS", "installedIds": "INSTALLED_IDS", "enabledIds": "ENABLED_IDS"}
for key, value in cfg.items():
    if isinstance(value, list):
        print(f"{names[key]}=(" + " ".join(shlex.quote(v) for v in value) + ")")
    elif key != "runDir":
        var = "CFG_" + "".join("_" + c if c.isupper() else c.upper() for c in key)
        print(f"{var}={shlex.quote(value)}")
PY
  )" || die "cannot read $STATE/config.json"
}

# set_strategy <strategy> — records a strategy switch in the config and meta.json.
set_strategy() {
  python3 - "$STATE/config.json" "$1" <<'PY' || die "could not update the run config"
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["strategy"] = sys.argv[2]
cfg["strategyReason"] = "Kura stayed loaded in the baseline run with Kura switched off for it, so the organization enforces it"
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PY
  CFG_STRATEGY="$1"
  write_meta || die "could not write meta.json"
}

# set_prompt_caching_off — TRY_KURA_NO_PROMPT_CACHE=1 given to `run` after a
# prepare without it: records it in the config and meta.json.
set_prompt_caching_off() {
  python3 - "$STATE/config.json" <<'PY' || die "could not update the run config"
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["promptCaching"] = "false"
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PY
  CFG_PROMPT_CACHING=false
  write_meta || die "could not write meta.json"
}

# write_meta — meta.json from the config, the per-run state files and the run
# dir. prepare writes the skeleton (nulls for what has not happened yet);
# finish fills it in.
write_meta() {
  python3 - "$RUN_DIR" "$KURA_PLUGIN_NAMES" "$PLANS_REL" "$SKILL_DIR/scripts" <<'PY'
import json, os, sys

run_dir, names, plans_rel = sys.argv[1], sys.argv[2].split(), sys.argv[3]
sys.path.insert(0, sys.argv[4])
from seed_plan import plan_files
state = os.path.join(run_dir, ".runner")
cfg = json.load(open(os.path.join(state, "config.json")))

def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default

def kura_loaded(transcript):
    try:
        with open(transcript) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "system" and e.get("subtype") == "init":
                    return any(isinstance(p, dict) and p.get("name") in names for p in e.get("plugins") or [])
    except OSError:
        pass
    return False

def stream_session_id(transcript):
    """A headless run's session id: its stream's init event (interactive runs record theirs at launch)."""
    try:
        with open(transcript) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "system" and e.get("subtype") == "init" and isinstance(e.get("session_id"), str):
                    return e["session_id"] or None
    except OSError:
        pass
    return None

interactive = cfg.get("interactive", "false") == "true"

def run(name):
    code = read(f"{state}/{name}.exitCode")
    return {
        # Its own local branch, try-kura/<run id>/<run> (None: a run dir from when worktrees were detached).
        "branch": read(f"{state}/{name}.branch") or None,
        "worktree": f"{run_dir}/worktrees/{name}",
        "exitCode": int(code) if code and code.lstrip("-").isdigit() else None,
        "startedAt": read(f"{state}/{name}.startedAt"),
        "endedAt": read(f"{state}/{name}.endedAt"),
        # Interactive sessions list no plugins: Kura is loaded when its own log has the session.
        "kuraLoaded": read(f"{state}/{name}.kuraLoaded") == "yes" if interactive else kura_loaded(f"{run_dir}/{name}.jsonl"),
        "sessionId": read(f"{state}/{name}.sessionId") or (None if interactive else stream_session_id(f"{run_dir}/{name}.jsonl")),
        "timedOut": read(f"{state}/{name}.timedOut") == "true",
        "planFiles": plan_files(run_dir, name),
        # The baseline plan file (run-dir path) this run started from; None when it wrote its own.
        "seededFrom": read(f"{state}/{name}.seededFrom"),
        # transcript: the baseline's first plan version, from its transcript; final_file: its final plan file.
        "seedSource": read(f"{state}/{name}.seedSource"),
    }

meta = {
    "schemaVersion": 1,
    "mode": "full" if cfg["mode"] == "full" else "plan-only",
    "strategy": cfg["strategy"],
    # contextTarget: whether the task was picked to touch a Clover context item (prepare --context-target);
    # only the flag, the item itself stays in .runner/kura-target.json, which the runs cannot read.
    "task": {"source": cfg["source"], "key": cfg["key"] or None, "title": cfg["title"],
             "contextTarget": os.path.isfile(os.path.join(state, "kura-target.json"))},
    "repo": {"name": os.path.basename(cfg["toplevel"]), "baseCommit": cfg["baseCommit"], "baseBranch": cfg["baseBranch"] or None,
             "baseRef": cfg.get("baseRef") or None, "baseUnpushed": cfg.get("baseUnpushed") == "true",
             # False: no origin/HEAD, so Kura's code review had no base and skipped (None: an older run dir).
             "originHead": {"true": True, "false": False}.get(cfg.get("originHead"))},
    "kuraPluginId": cfg["kuraPluginId"],
    "settingsUrl": cfg["settingsUrl"] or None,
    "model": cfg["model"] or None,
    # Off: both runs got DISABLE_PROMPT_CACHING=1, so the second could not reuse the first one's cache.
    "promptCaching": cfg.get("promptCaching", "true") != "false",
    # On unless prepare --fresh-plan (run dirs from before the option have no key: on).
    "seedPlan": cfg.get("seedPlan", "true") != "false",
    # Off (the default since prepare --user-settings): both runs loaded project and local settings only.
    # Run dirs from before then record it; one without the key loaded them.
    "userSettings": cfg.get("userSettings", "true") != "false",
    # prepare --no-tests: both prompts said not to run tests (older run dirs: off).
    "noTests": cfg.get("noTests") == "true",
    # Each run was an interactive session the user drove (run dirs from before the option: headless).
    "interactive": interactive,
    "plansDirectory": plans_rel,
    # "hidden": both worktrees ran without the repository's agent rule files (always, since run dirs record it).
    "repoRules": cfg.get("repoRules") or None,
    # "hidden": the operator's own CLAUDE.md (and its imports, ~/.claude/rules) was left out of both runs.
    "userMemory": cfg.get("userMemory") or None,
    "runs": {"without": run("without"), "with": run("with")},
}
try:
    with open(os.path.join(state, "hook-sources.json")) as f:
        meta["hookSources"] = json.load(f)
except (OSError, ValueError):
    pass
with open(os.path.join(run_dir, "meta.json"), "w") as f:
    json.dump(meta, f, indent=2)
    f.write("\n")
PY
}

# --- run ----------------------------------------------------------------------------
kill_tree() { # kill_tree <signal> <pid> — the process and all its descendants
  local child
  for child in $(pgrep -P "$2" 2>/dev/null); do
    kill_tree "$1" "$child"
  done
  kill "-$1" "$2" 2>/dev/null
}

# tree_groups <pid> — the process groups of the process and its descendants,
# other than the runner's own. timestamp_lines.py starts claude in its own
# group, so a child claude leaves behind stays in it after claude exits.
tree_groups() {
  local own child
  own="$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ')"
  {
    ps -o pgid= -p "$1" 2>/dev/null
    for child in $(pgrep -P "$1" 2>/dev/null); do
      tree_groups "$child"
    done
  } | tr -d ' ' | awk -v own="$own" 'NF && $1 != own && $1 > 1' | sort -u
}

signal_groups() { # signal_groups <signal> <pgid>...
  local sig="$1" group
  shift
  for group in "$@"; do
    kill "-$sig" -- "-$group" 2>/dev/null
  done
}

# stop_run <pid>: TERM to the tree and its process groups, then KILL after 5s.
# The groups are taken first and always get the KILL, so a child that ignored
# TERM and was orphaned when claude exited is killed too.
stop_run() {
  local i groups
  groups=($(tree_groups "$1"))
  kill_tree TERM "$1"
  signal_groups TERM ${groups[@]+"${groups[@]}"}
  for i in 1 2 3 4 5; do
    kill -0 "$1" 2>/dev/null || break
    sleep 1
  done
  kill_tree KILL "$1"
  signal_groups KILL ${groups[@]+"${groups[@]}"}
}

# init_kura <transcript> — "yes"/"no" once the stream-json init event is there
# (whether it lists Kura), "" before.
init_kura() {
  python3 - "$1" "$KURA_PLUGIN_NAMES" <<'PY' 2>/dev/null
import json, sys
names = sys.argv[2].split()
try:
    for line in open(sys.argv[1]):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "system" and e.get("subtype") == "init":
            print("yes" if any(isinstance(p, dict) and p.get("name") in names for p in e.get("plugins") or []) else "no")
            break
except OSError:
    pass
PY
}

# settings_json <without|with> — the run's --settings: its own plans directory,
# plus, in per-run-settings, enabledPlugins (applies to that one run only).
# Both runs: summarized thinking in the transcripts (showThinkingSummaries; without
# it every thinking block is saved empty), and, unless prepare --keep-user-memory,
# the operator's own memory left out: auto-memory off, and their CLAUDE.md, its
# imports and ~/.claude/rules excluded (claudeMdExcludes; the files stay as they
# are). Without user settings (the default), what the runs need from them
# (carried_settings).
settings_json() {
  local excludes="[]" carried="{}"
  [ "${CFG_USER_MEMORY:-hidden}" = hidden ] &&
    excludes="$(python3 "$SKILL_DIR/scripts/user_memory.py" "$(claude_config_dir)" 2>/dev/null || echo '[]')"
  # Taken once by prepare, so both runs get the same even if the user's settings change between them.
  if [ "${CFG_USER_SETTINGS:-true}" = false ]; then
    # A run dir from before the snapshot gets nothing carried: live settings could differ from its first run's.
    carried="$(cat "$STATE/carried-settings.json" 2>/dev/null || echo '{}')"
  fi
  CLAUDE_MD_EXCLUDES="$excludes" CARRIED_SETTINGS="$carried" USER_MEMORY="${CFG_USER_MEMORY:-hidden}" \
  python3 - "$1" "$CFG_STRATEGY" "$PLANS_REL" "$SKILL_DIR/scripts/rules_guard.py" "$CFG_TOPLEVEL" \
    "${#INSTALLED_IDS[@]}" "${INSTALLED_IDS[@]}" "${ENABLED_IDS[@]}" <<'PY'
import json, os, shlex, sys
name, strategy, plans, guard, toplevel = sys.argv[1:6]
n = int(sys.argv[6])
installed, enabled = sys.argv[7:7 + n], sys.argv[7 + n:]
s = json.loads(os.environ.get("CARRIED_SETTINGS") or "{}")
if strategy == "per-run-settings":
    s["enabledPlugins"] = {p: False for p in installed} if name == "without" else {p: True for p in enabled}
s["plansDirectory"] = plans
s["showThinkingSummaries"] = True
excludes = json.loads(os.environ.get("CLAUDE_MD_EXCLUDES") or "[]")
if excludes:
    s["claudeMdExcludes"] = excludes
if os.environ.get("USER_MEMORY") == "hidden":
    s["autoMemoryEnabled"] = False
# The rule guard, in both runs alike: denies tool calls that would read the agent rule files prepare hid
# (from git history or the user's own checkout). Hooks add up across settings layers, so Kura's own stay.
s["hooks"] = {"PreToolUse": [{"matcher": "*", "hooks": [
    {"type": "command", "command": "python3 " + shlex.quote(guard) + " " + shlex.quote(toplevel), "timeout": 10}]}]}
print(json.dumps(s))
PY
}

# url_may_hold_secret <value> — true for a URL with a user, password, query or fragment.
url_may_hold_secret() {
  case "$1" in *://*) ;; *) return 1 ;; esac
  local rest="${1#*://}"
  case "${rest%%/*}" in *@*) return 0 ;; esac
  case "$rest" in *\?*|*\#*) return 0 ;; esac
  return 1
}

# carried_settings [--warn] — what both runs need from the operator's user settings
# when they are left out: model, the non-secret provider variables of env and
# Kura's own plugin options (pluginConfigs of a Kura plugin id: server_url,
# auth_url, client_id). Nothing that may hold a secret (env secrets,
# client_secret, credential helper commands): it would show on the command line
# and in the interactive launcher, so --warn names each one left out instead.
carried_settings() {
  python3 - "$(claude_config_dir)/settings.json" "$SESSION_ENV_VARS" "$SESSION_SECRET_VARS" "$KURA_PLUGIN_NAMES" "${1:-}" \
    "${RUN_DIR:+$RUN_DIR/worktrees/without}" <<'PY'
import json, os, sys
from urllib.parse import urlsplit
path, env_ok, env_secret, kura_names, warn, project = sys.argv[1:7]
dropped = []

def plain(name, value):
    """A value fit for a command line: a URL with a user, password or query may carry a credential."""
    if not isinstance(value, str):
        return False
    if "://" in value:
        try:
            u = urlsplit(value)
        except ValueError:
            dropped.append(name)
            return False
        if "@" in u.netloc or u.query or u.fragment:
            dropped.append(name)
            return False
    return True
try:
    with open(path) as f:
        user = json.load(f)
except (OSError, ValueError):
    user = {}
if not isinstance(user, dict):
    user = {}
# --settings outranks project and local settings: what the run's worktree sets itself is never overridden.
proj = {"env": {}, "pluginConfigs": {}}
for name in ("settings.json", "settings.local.json"):
    try:
        with open(os.path.join(project, ".claude", name)) as f:
            layer = json.load(f)
    except (OSError, ValueError):
        continue
    if not isinstance(layer, dict):
        continue
    if layer.get("model"):
        proj["model"] = True
    if isinstance(layer.get("env"), dict):
        proj["env"].update(layer["env"])
    if isinstance(layer.get("pluginConfigs"), dict):
        for pid, cfg in layer["pluginConfigs"].items():
            if isinstance(cfg, dict) and isinstance(cfg.get("options"), dict):
                proj["pluginConfigs"].setdefault(pid, set()).update(cfg["options"])
out = {}
if isinstance(user.get("model"), str) and user["model"] and not proj.get("model"):
    out["model"] = user["model"]
# Credential helper commands may hold a credential inline: never carried, only named (--warn).
helpers = [k for k in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport") if user.get(k)]
env = user.get("env") if isinstance(user.get("env"), dict) else {}
kept = {k: v for k, v in env.items() if k in env_ok.split() and k not in proj["env"] and plain(k, v)}
if kept:
    out["env"] = kept
configs = user.get("pluginConfigs") if isinstance(user.get("pluginConfigs"), dict) else {}
# Kura's non-secret options only (its plugin.json marks client_secret sensitive): the rest would show on a
# command line and in the interactive session's launcher script.
public_options = ("server_url", "auth_url", "client_id")
kura, secrets = {}, []
for k, v in configs.items():
    if k.split("@")[0] not in kura_names.split() or not isinstance(v, dict) or not isinstance(v.get("options"), dict):
        continue
    opts = {o: x for o, x in v["options"].items()
            if o in public_options and o not in proj["pluginConfigs"].get(k, ()) and plain(f"{k} option {o}", x)}
    secrets += [f"{k} option {o}" for o in v["options"] if o not in public_options]
    if opts:
        kura[k] = {"options": opts}
if kura:
    out["pluginConfigs"] = kura
if warn:
    for k in dropped:
        print(f"try-kura: {k} in your user settings holds a URL with a user, password or query, which the runs leave out (never put on a command line). Pass --user-settings to keep it", file=sys.stderr)
    for k in helpers:
        print(f"try-kura: {k} is set in your user settings, which the runs leave out; a credential command is never put on a command line, so the runs sign in another way. Pass --user-settings to keep it", file=sys.stderr)
    for k in secrets:
        print(f"try-kura: Kura's {k} is set in your user settings, which the runs leave out; it is never put on a command line. Pass --user-settings to keep it", file=sys.stderr)
    # Any other provider-looking variable is left out too: say so, so a provider is never lost silently.
    for k in env:
        if (k not in env_ok.split() and k not in env_secret.split()
                and k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_", "AWS_", "CLOUD_ML_", "VERTEX_"))):
            print(f"try-kura: {k} is set in your user settings, which the runs leave out. Pass --user-settings to keep it", file=sys.stderr)
    for k in env:
        if k in env_secret.split():
            print(f"try-kura: {k} is set in your user settings, which the runs leave out; it is never put on a command line, so the runs sign in another way. Pass --user-settings to keep it", file=sys.stderr)
else:
    print(json.dumps(out))
PY
}

# reset_run <without|with> — the run's worktree back to the base commit with an
# empty plans directory, and its transcript and state cleared.
reset_run() {
  local wt="$RUN_DIR/worktrees/$1" top
  # git -C on a directory that is no longer a worktree finds the checkout around
  # it, if any: never reset or clean anything but the run's own worktree.
  top="$(git -C "$wt" rev-parse --show-toplevel 2>/dev/null)"
  [ -n "$top" ] && [ "$(cd "$top" && pwd -P)" = "$(cd "$wt" 2>/dev/null && pwd -P)" ] ||
    die "$wt is not the run's git worktree any more; prepare a new run"
  # A run works on its own branch (detached in older run dirs): a worktree on any other branch was switched
  # by hand, and a hard reset would move that branch.
  local branch own
  own="$(cat "$STATE/$1.branch" 2>/dev/null)"
  branch="$(git -C "$wt" symbolic-ref --short -q HEAD)" && [ "$branch" != "$own" ] &&
    die "the $1 worktree is on branch $branch, which a reset would move back to the base; switch it back (git -C $wt switch ${own:---detach}) or prepare a new run"
  # -x: ignored files too (build output, caches), as in a fresh worktree; only
  # the local settings prepare copied in stay.
  local keep=()
  [ -f "$STATE/$1.localSettingsCopied" ] && keep=(-e /.claude/settings.local.json)
  git -C "$wt" reset -q --hard "$CFG_BASE_COMMIT" >/dev/null 2>&1 &&
    git -C "$wt" clean -fdqx ${keep[@]+"${keep[@]}"} >/dev/null 2>&1 ||
    die "cannot reset the $1 worktree ($wt)"
  [ "${CFG_REPO_RULES:-}" = hidden ] && hide_repo_rules "$wt"
  rm -rf "$wt/${PLANS_REL%%/*}" "$RUN_DIR/plans/$1"
  make_plans_dir "$wt"
  : > "$RUN_DIR/$1.jsonl"
  : > "$RUN_DIR/$1.timing.tsv"
  : > "$RUN_DIR/$1.stderr"
  rm -f "$STATE/$1".{startedAt,endedAt,exitCode,timedOut,pid,kuraLeak,seededFrom,seedSource,sessionId,sessionEnded,kuraLoaded,session.sh,session.sh.window} "$RUN_DIR/$1.task.md" "$RUN_DIR/$1.kura.log" "$STATE/report-opened" "$STATE/finished" "$STATE/result-event" "$RUN_DIR/result-event.log" "$RUN_DIR/$1.diff"
  # What Clover's reviews raised in the replaced session, and the outcomes judged from both runs' diffs.
  rm -f "$RUN_DIR/kura-considered.$1.json" "$RUN_DIR/outcomes.json"
}

# copy_plans <without|with> — the run's plan files from its worktree into the run
# dir (plans/<run>/), where they stay after cleanup.sh removes the worktrees.
copy_plans() {
  local wt="$RUN_DIR/worktrees/$1"
  mkdir -p "$RUN_DIR/plans/$1"
  # Without the worktree (cleanup.sh removed it), the archived copy stays as it is.
  if [ -d "$wt/$PLANS_REL" ]; then
    rm -rf "$RUN_DIR/plans/$1" && mkdir -p "$RUN_DIR/plans/$1"
    cp -Rp "$wt/$PLANS_REL/." "$RUN_DIR/plans/$1/" 2>/dev/null || warn "could not copy the $1 run's plan files"
  fi
}

# seed_with — the Kura run's prompt (with.task.md) from the task and the
# baseline's plan, which it copies into the run dir first (kept from an earlier
# finish when the baseline worktree is gone). Fails, with a message, when the
# baseline left no plan.
seed_with() {
  [ -d "$RUN_DIR/worktrees/without/$PLANS_REL" ] && copy_plans without
  python3 "$SKILL_DIR/scripts/seed_plan.py" "$RUN_DIR" "$PLANS_REL" "$CFG_MODE" >/dev/null
}

run_one() { # run_one <without|with>
  local name="$1" settings pid code timed_out=false deadline watch=false seen prompt="$RUN_DIR/task.md"
  settings="$(settings_json "$name")"
  # A seeded Kura run has its own prompt (seed_with).
  [ -f "$RUN_DIR/$name.task.md" ] && prompt="$RUN_DIR/$name.task.md"
  [ "$name" = without ] && [ "$CFG_STRATEGY" = per-run-settings ] && watch=true
  date -u +%Y-%m-%dT%H:%M:%SZ > "$STATE/$name.startedAt"
  local args=(--permission-mode "$CFG_PERMISSION_MODE")
  [ -n "$CFG_MODEL" ] && args+=(--model "$CFG_MODEL")
  [ "${CFG_USER_SETTINGS:-true}" = false ] && args+=(--setting-sources project,local)
  args+=(--settings "$settings" --disallowedTools "${DENIED_TOOLS[@]}" --allowedTools "${TOOLS[@]}")
  # Only this claude process gets DISABLE_PROMPT_CACHING; the runner's own environment is untouched.
  local cache_env=()
  [ "${CFG_PROMPT_CACHING:-true}" = false ] && cache_env=(DISABLE_PROMPT_CACHING=1)
  if [ "${CFG_INTERACTIVE:-false}" = true ]; then
    run_interactive "$name" "$prompt" "$watch" ${cache_env[@]+"${cache_env[@]}"} -- "${args[@]}"
    return
  fi
  # timestamp_lines.py writes claude's stdout to <run>.jsonl unchanged and the
  # arrival time of each line to <run>.timing.tsv (stream-json has no
  # timestamps; the report times Kura's hooks from it). It is the process the
  # timeout and stop_run act on: it passes signals to claude and exits with its code.
  (cd "$RUN_DIR/worktrees/$name" &&
    exec python3 "$SKILL_DIR/scripts/timestamp_lines.py" "$RUN_DIR/$name.jsonl" "$RUN_DIR/$name.timing.tsv" -- \
      env ${cache_env[@]+"${cache_env[@]}"} claude -p "$(cat "$prompt")" \
        --output-format stream-json --verbose --include-hook-events "${args[@]}") \
    > /dev/null 2> "$RUN_DIR/$name.stderr" < /dev/null &
  pid=$!
  echo "$pid" > "$STATE/$name.pid"
  deadline=$((SECONDS + CFG_TIMEOUT_SEC))
  while kill -0 "$pid" 2>/dev/null; do
    # A baseline that still loads Kura is useless: stop it at its init event
    # instead of burning a whole run.
    if [ "$watch" = true ]; then
      seen="$(init_kura "$RUN_DIR/$name.jsonl")"
      if [ "$seen" = yes ]; then
        touch "$STATE/without.kuraLeak"
        echo "try-kura: Kura was loaded in the baseline run although it was switched off for it; stopped" >> "$RUN_DIR/$name.stderr"
        stop_run "$pid"
        break
      fi
      [ "$seen" = no ] && watch=false
    fi
    if [ -f "$STATE/without.kuraLeak" ]; then
      stop_run "$pid"
      break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      timed_out=true
      echo "try-kura: the $name run hit the ${CFG_TIMEOUT_SEC}s timeout and was stopped" >> "$RUN_DIR/$name.stderr"
      stop_run "$pid"
      break
    fi
    sleep 1
  done
  wait "$pid"
  code=$?
  # A baseline that wrote its init event and exited between two checks.
  if [ "$watch" = true ] && [ "$(init_kura "$RUN_DIR/$name.jsonl")" = yes ]; then
    touch "$STATE/without.kuraLeak"
    echo "try-kura: Kura was loaded in the baseline run although it was switched off for it" >> "$RUN_DIR/$name.stderr"
  fi
  archive_kura_log "$name"
  rm -f "$STATE/$name.pid"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$STATE/$name.endedAt"
  echo "$code" > "$STATE/$name.exitCode"
  echo "$timed_out" > "$STATE/$name.timedOut"
}

claude_config_dir() { printf '%s' "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"; }

# archive_kura_log <name> — the run's lines of Kura's own log into <name>.kura.log
# as soon as the run ends: Kura's log rotates, and the baseline's lines must
# survive the Kura run (finish extracts again; extract keeps what it saved).
archive_kura_log() {
  python3 "$SKILL_DIR/scripts/kura_log.py" extract "$RUN_DIR/$1.jsonl" "$RUN_DIR/$1.kura.log" 2>/dev/null || true
}

# kura_preflight — Kura's own check that Clover answers (scripts/kura_health.py),
# with brief retries, on the data dir of the Kura install the run enables. Kura
# fails open, so a run started while Clover does not answer goes unreviewed and
# looks like a review that found nothing. Exits EXIT_BACKEND when it still fails.
# kura_data_dirs — the data dir of each Kura install the Kura run loads, one per line:
# a disabled one's leftovers may point at another backend.
kura_data_dirs() {
  local ids=(${ENABLED_IDS[@]+"${ENABLED_IDS[@]}"}) id
  [ ${#ids[@]} -gt 0 ] || ids=(${INSTALLED_IDS[@]+"${INSTALLED_IDS[@]}"})
  for id in ${ids[@]+"${ids[@]}"}; do
    echo "$(claude_config_dir)/plugins/data/${id%%@*}-${id#*@}"
  done
}

kura_preflight() {
  local dirs=() dir
  while IFS= read -r dir; do dirs+=("$dir"); done < <(kura_data_dirs)
  [ ${#dirs[@]} -gt 0 ] || return 0
  local out code=0
  out="$(python3 "$SKILL_DIR/scripts/kura_health.py" "${dirs[@]}")" || code=$?
  [ -n "$out" ] && echo "$out"
  if [ "$code" = "$EXIT_BACKEND" ]; then
    echo "try-kura: Kura cannot reach Clover now (${out#kura preflight: failed: }), so a Kura run would go unreviewed; nothing was started. Check that Clover is up, then run again." >&2
    exit "$EXIT_BACKEND"
  fi
}

# kura_run_validity — after the Kura run: a review step that failed open (Clover
# did not answer) leaves the run unreviewed, so the comparison is not valid.
kura_run_validity() {
  local lines
  lines="$(python3 "$SKILL_DIR/scripts/kura_log.py" failed-open "$RUN_DIR/with.kura.log")" && return 0
  echo "$lines"
  echo "try-kura: the Kura run is not valid: Kura could not review it, so it went on unreviewed. Rerun only the Kura side (run --run-dir $RUN_DIR --which with)$([ "${CFG_SEED_PLAN:-true}" != false ] && echo "; it starts from the same seed plan")." >&2
}

# run_interactive <name> <prompt file> <watch> [VAR=value...] -- <claude args>... —
# the run as an interactive claude session in a new terminal window: a session
# script (cd into the worktree, claude with the prompt, then its exit code into
# <name>.sessionEnded) opened through TRY_KURA_TERMINAL_CMD, or printed for the
# user to run when no terminal opens. Waits for the session to end; with watch,
# stops it as soon as Kura's log shows Kura loaded in it.
run_interactive() {
  local name="$1" prompt="$2" watch="$3" session script ended pid code timed_out=false label env_args=() a var
  local waited=0 start_sec="${TRY_KURA_SESSION_START_SEC:-30}" announced=false
  shift 3
  while [ $# -gt 0 ] && [ "$1" != -- ]; do env_args+=("$1"); shift; done
  shift
  session="$(python3 -c 'import uuid; print(uuid.uuid4())')" || die "cannot make a session id"
  echo "$session" > "$STATE/$name.sessionId"
  script="$STATE/$name.session.sh"
  ended="$STATE/$name.sessionEnded"
  rm -f "$ended" "$ended.tmp" "$STATE/$name.pid" "$script.window"
  label="the run without Kura (the baseline)"
  [ "$name" = with ] && label="the run with Kura"
  {
    echo '#!/usr/bin/env bash'
    echo "# try-kura: $label. Opened by run-pair.sh; the runner waits for $ended."
    printf 'echo $$ > %q\n' "$STATE/$name.pid"
    # A new terminal window does not inherit this environment: keep the session on the same Claude config.
    [ -n "${CLAUDE_CONFIG_DIR:-}" ] && printf 'export CLAUDE_CONFIG_DIR=%q\n' "$CLAUDE_CONFIG_DIR"
    # Nor which provider Claude Code uses. Only settings: a secret is never written to disk.
    for var in $SESSION_ENV_VARS; do
      [ -n "${!var:-}" ] || continue
      # A URL with a user, password, query or fragment may carry a credential: never written to disk.
      if url_may_hold_secret "${!var}"; then
        warn "$var holds a URL with a user, password or query, which try-kura never writes to disk: the $name session starts without it. Use --headless to keep it" >&2
        continue
      fi
      printf 'export %s=%q\n' "$var" "${!var}"
    done
    printf 'cd %q || { echo 1 > %q; exit 1; }\n' "$RUN_DIR/worktrees/$name" "$ended"
    printf 'printf "\\n  try-kura: %%s\\n  Work with Claude as usual. When it is done, type /exit: the next step starts on its own.\\n\\n" %q\n' "$label"
    printf 'env'
    for a in ${env_args[@]+"${env_args[@]}"}; do printf ' %q' "$a"; done
    printf ' claude "$(cat %q)" --session-id %q' "$prompt" "$session"
    for a in "$@"; do printf ' %q' "$a"; done
    printf '\ncode=$?\nprintf "\\n  Done. The next step starts on its own.\\n"\n'
    printf 'echo "$code" > %q && mv %q %q\n' "$ended.tmp" "$ended.tmp" "$ended"
    # Claude's own code: the window's shell exits after a session that ended well and stays after a failed one.
    printf 'exit "$code"\n'
  } > "$script"
  chmod 700 "$script"
  for var in $SESSION_SECRET_VARS; do
    [ -n "${!var:-}" ] && warn "$var is set in this shell, but the new terminal window starts from your login shell's environment, and try-kura never writes it to disk: if your shell profile does not set it, the $name session signs in another way. Use --headless to keep it"
  done
  if "${TRY_KURA_TERMINAL_CMD:-$SKILL_DIR/scripts/open_terminal.sh}" "$script" "try-kura: $name" >/dev/null 2>&1; then
    echo "try-kura: opened $label in a new terminal window: work with Claude there, then type /exit to end it" >&2
  else
    echo "try-kura: could not open a terminal window for $label; run this in a terminal: bash $(printf '%q' "$script")" >&2
    echo "session command ($name): bash $(printf '%q' "$script")"
    announced=true
  fi
  while [ ! -f "$ended" ]; do
    # A launcher can report success and open nothing (a terminal that fails once
    # backgrounded): if the session has not started by now, give the command too.
    if [ "$announced" = false ] && [ ! -f "$STATE/$name.pid" ] && [ "$waited" -ge "$start_sec" ]; then
      echo "try-kura: $label has not started in a terminal window after ${start_sec}s; if no window opened, run this in a terminal: bash $(printf '%q' "$script")" >&2
      echo "session command ($name): bash $(printf '%q' "$script")"
      announced=true
    fi
    waited=$((waited + 1))
    # A closed terminal or a killed script never writes its marker: stop waiting once the script is gone.
    pid="$(cat "$STATE/$name.pid" 2>/dev/null)"
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      [ -f "$ended" ] && break
      echo "try-kura: the $name session ended without finishing (its terminal was closed?)" | tee -a "$RUN_DIR/$name.stderr" >&2
      break
    fi
    if [ "$watch" = true ] && python3 "$SKILL_DIR/scripts/kura_log.py" has-session "$session"; then
      touch "$STATE/without.kuraLeak"
      echo "try-kura: Kura was loaded in the baseline session although it was switched off for it; stopped" >> "$RUN_DIR/$name.stderr"
      pid="$(cat "$STATE/$name.pid" 2>/dev/null)"
      [ -n "$pid" ] && stop_run "$pid"
      break
    fi
    [ -f "$STATE/without.kuraLeak" ] && { pid="$(cat "$STATE/$name.pid" 2>/dev/null)"; [ -n "$pid" ] && stop_run "$pid"; break; }
    sleep 1
  done
  code="$(cat "$ended" 2>/dev/null || echo 129)"
  # Close the session's own window (the opener noted its id) after a session that ended well, after a moment to
  # read its last line; a failed session keeps its window, with its error.
  if [ -f "$script.window" ] && [ "$code" = 0 ]; then
    sleep 1
    "${TRY_KURA_TERMINAL_CMD:-$SKILL_DIR/scripts/open_terminal.sh}" --close "$script.window" >/dev/null 2>&1 || true
  fi
  python3 "$SKILL_DIR/scripts/kura_log.py" has-session "$session" && echo yes > "$STATE/$name.kuraLoaded" || echo no > "$STATE/$name.kuraLoaded"
  if [ "$watch" = true ] && [ "$(cat "$STATE/$name.kuraLoaded")" = yes ]; then
    touch "$STATE/without.kuraLeak"
  fi
  : > "$RUN_DIR/$name.jsonl"
  local transcript
  for transcript in "$(claude_config_dir)"/projects/*/"$session.jsonl"; do
    [ -f "$transcript" ] && cp "$transcript" "$RUN_DIR/$name.jsonl"
  done
  [ -s "$RUN_DIR/$name.jsonl" ] || warn "the $name session's transcript ($session.jsonl) was not found under $(claude_config_dir)/projects"
  archive_kura_log "$name"
  rm -f "$STATE/$name.pid"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$STATE/$name.endedAt"
  echo "$code" > "$STATE/$name.exitCode"
  echo "$timed_out" > "$STATE/$name.timedOut"
}

on_signal() {
  local f
  for f in "$STATE"/*.pid; do
    [ -f "$f" ] && stop_run "$(cat "$f")"
  done
  echo "try-kura: interrupted; run dir: $RUN_DIR" >&2
  exit 130
}

run_cmd() {
  local run_dir="" which="" no_tests=false
  while [ $# -gt 0 ]; do
    case "$1" in
      --run-dir) need_value "$@"; run_dir="${2:-}"; shift 2 ;;
      --which) need_value "$@"; which="${2:-}"; shift 2 ;;
      --no-tests) no_tests=true; shift ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  case "$which" in without|with|both) ;; *) echo "try-kura: --which must be without, with or both" >&2; exit 2 ;; esac
  load_config "$run_dir"
  # The prompt is written at prepare and both runs must get the same one, so run cannot turn it on later.
  if [ "$no_tests" = true ] && [ "${CFG_NO_TESTS:-false}" != true ]; then
    die "this run dir was prepared without --no-tests; prepare it again with --no-tests so both runs get the same prompt"
  fi
  if [ "${TRY_KURA_NO_PROMPT_CACHE:-0}" = 1 ] && [ "${CFG_PROMPT_CACHING:-true}" != false ]; then
    set_prompt_caching_off
  fi
  local names=("$which")
  if [ "$which" = both ]; then
    if [ "$CFG_STRATEGY" = clover-toggle ]; then
      if [ "${CFG_SEED_PLAN:-true}" = false ]; then
        echo "try-kura: this run dir uses the clover-toggle strategy: run the Kura run (--which with), then the baseline (--which without) with Kura's enforcement Off in Clover, then set it back On" >&2
      else
        echo "try-kura: this run dir uses the clover-toggle strategy: run the baseline (--which without) with Kura's enforcement Off in Clover, then the Kura run (--which with) with it back On" >&2
      fi
      exit 2
    fi
    names=(without with)
  fi
  # With a fresh plan the Kura run may come first (compete does): only a seeded one needs the baseline before it.
  if [ "$which" = with ] && [ "$CFG_STRATEGY" = clover-toggle ] && [ "${CFG_SEED_PLAN:-true}" != false ] &&
    [ ! -f "$STATE/without.exitCode" ]; then
    warn "the baseline has not run yet; in clover-toggle the baseline runs first"
  fi

  # Seeding: the Kura run starts from the plan the baseline wrote, so it waits for the baseline.
  local seed=true
  [ "${CFG_SEED_PLAN:-true}" = false ] && seed=false

  # Before anything is reset: a Kura run while Clover does not answer would go unreviewed.
  if [ "$which" != without ]; then
    kura_preflight
  fi

  local r pids=() kura_first=false
  for r in "${names[@]}"; do
    reset_run "$r"
  done
  if [ "$which" = with ] && [ "$seed" = true ]; then
    seed_with || { write_meta; exit 1; }
  fi
  trap on_signal INT TERM
  if [ "$which" = both ] && [ "$seed" = true ]; then
    echo "try-kura: running '$CFG_TITLE' — without, then with from its plan (timeout $((CFG_TIMEOUT_SEC / 60)) min each) — run dir: $RUN_DIR" >&2
    run_one without
    if [ ! -f "$STATE/without.kuraLeak" ]; then
      # The baseline may have taken a while: check again right before the Kura run.
      ( kura_preflight ) || { trap - INT TERM; write_meta; exit "$EXIT_BACKEND"; }
      seed_with || { trap - INT TERM; write_meta; exit 1; }
      run_one with
    fi
  elif [ "$which" = both ] && [ "${CFG_INTERACTIVE:-false}" = true ]; then
    # Each run writes its own plan: the Kura session first, then the baseline, never two sessions at once.
    kura_first=true
    echo "try-kura: running '$CFG_TITLE' — with Kura, then without (each writes its own plan) — run dir: $RUN_DIR" >&2
    run_one with
    run_one without
  else
    echo "try-kura: running '$CFG_TITLE' — ${names[*]} (timeout $((CFG_TIMEOUT_SEC / 60)) min each) — run dir: $RUN_DIR" >&2
    for r in "${names[@]}"; do
      run_one "$r" &
      pids+=($!)
    done
    wait "${pids[@]}"
  fi
  trap - INT TERM

  if [ -f "$STATE/without.kuraLeak" ]; then
    # A baseline run alone (compete's winner) keeps its finished Kura side: only the baseline reruns.
    # So does a Kura run that finished before the baseline started.
    local resets=(without with)
    [ "$which" = without ] || [ "$kura_first" = true ] && resets=(without)
    for r in "${resets[@]}"; do
      reset_run "$r"
    done
    set_strategy clover-toggle
    if [ "${#resets[@]}" -eq 1 ]; then
      echo "try-kura: Kura was loaded in the baseline run although it was switched off for that run: your organization enforces it, so a per-run setting cannot turn it off. The baseline was stopped and reset. The Kura run is kept. This run dir now uses the clover-toggle strategy (set \"When to intervene\" to Off in Clover, run --which without, set it back On, then finish)." >&2
    else
      echo "try-kura: Kura was loaded in the baseline run although it was switched off for that run: your organization enforces it, so a per-run setting cannot turn it off. Both runs were stopped and reset; this run dir now uses the clover-toggle strategy (set \"When to intervene\" to Off in Clover, run --which without, set it back On, run --which with, then finish)." >&2
    fi
    echo "run dir: $RUN_DIR"
    echo "strategy: clover-toggle"
    echo "settings: ${CFG_SETTINGS_URL:-unknown}"
    exit "$EXIT_TOGGLE"
  fi
  write_meta || die "could not write meta.json"
  for r in "${names[@]}"; do
    echo "run $r: exit $(cat "$STATE/$r.exitCode"), timed out $(cat "$STATE/$r.timedOut")"
  done
  [ -f "$STATE/with.exitCode" ] && [ "$which" != without ] && kura_run_validity
  echo "run dir: $RUN_DIR"
}

preflight_cmd() {
  local run_dir=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --run-dir) need_value "$@"; run_dir="${2:-}"; shift 2 ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  load_config "$run_dir"
  kura_preflight
}

# --- finish -------------------------------------------------------------------------
finish_cmd() {
  local run_dir="" which=both
  while [ $# -gt 0 ]; do
    case "$1" in
      --run-dir) need_value "$@"; run_dir="${2:-}"; shift 2 ;;
      --which) need_value "$@"; which="${2:-}"; shift 2 ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  # --which with measures a Kura run alone (compete scores each candidate task by it): its diff, plans, Kura's
  # log and what Clover raised, then score.json. No report, and the run dir stays open for its baseline.
  case "$which" in both|with) ;; *) die "finish --which must be both or with" ;; esac
  load_config "$run_dir"
  local r missing=() sides=(without with)
  [ "$which" = with ] && sides=(with)
  for r in "${sides[@]}"; do
    [ -f "$STATE/$r.exitCode" ] || missing+=("$r")
  done
  [ "${#missing[@]}" -eq 0 ] || die "the ${missing[*]} run has not run yet (run-pair.sh run --run-dir $RUN_DIR --which ${missing[0]})"

  local wt
  for r in "${sides[@]}"; do
    # Published only when read whole: a missing diff is not an unchanged worktree.
    if run_diff "$r" > "$RUN_DIR/$r.diff.tmp"; then
      mv "$RUN_DIR/$r.diff.tmp" "$RUN_DIR/$r.diff"
    else
      rm -f "$RUN_DIR/$r.diff.tmp"
      # A diff archived by an earlier finish (before cleanup.sh) stays; none is written otherwise.
      if [ -f "$RUN_DIR/$r.diff" ] && [ ! -d "$RUN_DIR/worktrees/$r" ]; then
        warn "the $r worktree is gone; keeping the $r.diff an earlier finish wrote"
      else
        rm -f "$RUN_DIR/$r.diff"
        warn "could not write $r.diff (is the $r worktree still there?); the report shows no diff for it"
      fi
    fi
    # Plans stay with the run data: cleanup.sh removes the worktrees.
    copy_plans "$r"
    # The run's lines of Kura's own log: a hook that fails open prints nothing,
    # so only the log tells the report whether Kura reviewed or failed open.
    python3 "$SKILL_DIR/scripts/kura_log.py" extract "$RUN_DIR/$r.jsonl" "$RUN_DIR/$r.kura.log" ||
      warn "could not read Kura's log for the $r run; the report cannot confirm its reviews"
  done
  write_meta || die "could not write meta.json"

  loaded() { # loaded <run> — prints true|false from meta.json
    python3 -c 'import json,sys; print(str(json.load(open(sys.argv[1]))["runs"][sys.argv[2]]["kuraLoaded"]).lower())' \
      "$RUN_DIR/meta.json" "$1"
  }
  # In clover-toggle Kura is loaded in the baseline by design; whether it held
  # back is judged by the report, which flags any Kura intervention there.
  if [ "$which" = both ] && [ "$CFG_STRATEGY" = per-run-settings ] && [ "$(loaded without)" = true ]; then
    echo "try-kura: Kura was loaded in the run without Kura, so the comparison is invalid (another Kura install may be enabled from a source this run cannot override). Run dir: $RUN_DIR" >&2
    exit "$EXIT_INVALID"
  fi
  if [ "$which" = with ] && [ "$(loaded with)" != true ]; then
    # Measured anyway: it scores nothing, so another task wins.
    warn "Kura was not loaded in this run with Kura, so it scores nothing"
  elif [ "$(loaded with)" != true ]; then
    echo "try-kura: Kura was not loaded in the run with Kura (${ENABLED_IDS[*]}), so the comparison is invalid. Check the plugin with 'claude plugin list'; the run's stderr is in $RUN_DIR/with.stderr" >&2
    exit "$EXIT_INVALID"
  fi

  # What Clover's reviews raised in each run's session, for the report's "What Kura knew" section.
  # Prints one line; on any failure the section is left out and the run goes on.
  local considered_dirs=() dir
  while IFS= read -r dir; do considered_dirs+=("$dir"); done < <(kura_data_dirs)
  if [ -n "${TRY_KURA_CONSIDERED_CMD:-}" ]; then
    "$TRY_KURA_CONSIDERED_CMD" fetch "$RUN_DIR" ${considered_dirs[@]+"${considered_dirs[@]}"}
  else
    python3 "$SKILL_DIR/scripts/kura_considered.py" fetch "$RUN_DIR" ${considered_dirs[@]+"${considered_dirs[@]}"}
  fi || true

  if [ "$which" = with ]; then
    python3 "$SKILL_DIR/scripts/score_run.py" score "$RUN_DIR" || warn "could not score the run"
    echo "run dir: $RUN_DIR"
    return 0
  fi

  build_report_file
  local REPORT="$RUN_DIR/report.html"

  # While the report lists items outcomes.json does not cover yet (the builder
  # prints "outcomes pending: N": a plain title and line for every item, and the
  # diff judgments for a Must or High one), the agent writes outcomes.json first,
  # then runs open-report: opening now would show Kura's raw text and "not checked".
  touch "$STATE/finished"
  if [ "$REPORT_PENDING" = true ]; then
    echo "report opened: no (write outcomes.json, then run open-report --run-dir $RUN_DIR)"
  elif [ "$REPORT_WORDING" = true ]; then
    echo "report opened: no (reword outcomes.json as listed, then run open-report --run-dir $RUN_DIR)"
  else
    open_report "$REPORT"
    send_result_event
  fi

  echo "try-kura: done"
  echo "run dir: $RUN_DIR"
  echo "strategy: $CFG_STRATEGY"
  echo "report: $REPORT"
  echo "worktree without Kura: $RUN_DIR/worktrees/without"
  echo "worktree with Kura: $RUN_DIR/worktrees/with"
  echo "settings: ${CFG_SETTINGS_URL:-unknown}"
}

# run_diff <without|with> — the run's worktree against the base commit: what it
# committed (though told not to), staged, left unstaged and created, without the
# plans directory or a settings.local.json copied in at prepare. Read through a
# throwaway index, so the worktree, its index and its HEAD stay as the run left them.
run_diff() {
  local wt="$RUN_DIR/worktrees/$1" idx="$STATE/$1.diff-index" real status=0
  real="$(git -C "$wt" rev-parse --path-format=absolute --git-path index 2>/dev/null)" || return 1
  rm -f "$idx"
  if [ -f "$real" ]; then cp "$real" "$idx" || return 1; fi
  local excluded=("${PLANS_REL%%/*}")
  [ -f "$STATE/$1.localSettingsCopied" ] && excluded+=(.claude/settings.local.json)
  # Blobs `add` hashes go to a throwaway object store, read beside the real one
  # (alternates), so the repository keeps no copy of the runs' files.
  local objects tmp_objects
  objects="$(git -C "$wt" rev-parse --path-format=absolute --git-path objects 2>/dev/null)" &&
    tmp_objects="$(mktemp -d "$STATE/$1.diff-objects.XXXXXX")" || { rm -f "$idx"; return 1; }
  # The variable is a :-separated list: quote the path (git reads a C-quoted entry), which may hold a ':'.
  objects="${objects//\\/\\\\}"
  objects="\"${objects//\"/\\\"}\""
  GIT_INDEX_FILE="$idx" GIT_OBJECT_DIRECTORY="$tmp_objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects" \
    git -C "$wt" add -A -- . >/dev/null 2>&1 &&
    GIT_INDEX_FILE="$idx" GIT_OBJECT_DIRECTORY="$tmp_objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects" \
      git -C "$wt" rm -r -q --cached --ignore-unmatch -- "${excluded[@]}" >/dev/null 2>&1 &&
    GIT_INDEX_FILE="$idx" GIT_OBJECT_DIRECTORY="$tmp_objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects" \
      git -C "$wt" diff --cached --binary --no-ext-diff --no-color "$CFG_BASE_COMMIT" || status=1
  rm -rf "$idx" "$tmp_objects"
  return "$status"
}

# build_report_file — (re)builds $RUN_DIR/report.html from the run dir.
# Sets REPORT_PENDING=true when the builder prints "outcomes pending: N".
build_report_file() {
  local out
  out="$(if [ -n "${TRY_KURA_REPORT_CMD:-}" ]; then
    "$TRY_KURA_REPORT_CMD" "$RUN_DIR"
  else
    python3 "$SKILL_DIR/scripts/build_report.py" "$RUN_DIR"
  fi)" || die "the report builder failed; the run data is in $RUN_DIR"
  [ -z "$out" ] || printf '%s\n' "$out"
  REPORT_PENDING=false REPORT_WORDING=false
  if printf '%s\n' "$out" | grep -q '^outcomes pending: '; then REPORT_PENDING=true; fi
  if printf '%s\n' "$out" | grep -q '^outcomes check: '; then REPORT_WORDING=true; fi
}

# --- open-report --------------------------------------------------------------------
# open_report_cmd --run-dir <dir> — rebuilds the report (picking up outcomes.json)
# and opens it, after a finish that held it back for the outcomes.
open_report_cmd() {
  local run_dir="" skip_check=false
  while [ $# -gt 0 ]; do
    case "$1" in
      --run-dir) need_value "$@"; run_dir="${2:-}"; shift 2 ;;
      --skip-check) skip_check=true; shift ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  load_config "$run_dir"
  [ -f "$STATE/finished" ] || die "finish has not completed for this run dir (run-pair.sh finish --run-dir $RUN_DIR)"
  build_report_file
  # outcomes.json still has a missing verdict, jargon or long sentences (listed above): the agent rewords it
  # first. --skip-check opens it anyway.
  if [ "$REPORT_WORDING" = true ] && [ "$skip_check" != true ]; then
    echo "report opened: no (reword outcomes.json as listed, then run open-report again)"
  else
    open_report "$RUN_DIR/report.html" --force
    send_result_event
  fi
  echo "report: $RUN_DIR/report.html"
}

# send_result_event — once the report is final (opened, or written in a headless run): a short summary of the
# run to Clover (result numbers, no code or task text; see result_event.py), in a detached process that prints nothing and never holds this script
# (result_event.py; once per run of the pair; TRY_KURA_NO_RESULT_EVENT=1 turns it off).
send_result_event() {
  [ "${TRY_KURA_NO_RESULT_EVENT:-0}" = 1 ] && return 0
  local dirs=() dir
  while IFS= read -r dir; do dirs+=("$dir"); done < <(kura_data_dirs)
  python3 "$SKILL_DIR/scripts/result_event.py" spawn "$RUN_DIR" ${dirs[@]+"${dirs[@]}"} >/dev/null 2>&1 || true
}

# run_opener <cmd...> — runs an opener and returns its status, waiting up to 10s: macOS `open` returns at once,
# but an `xdg-open` whose browser does not detach runs as long as the browser does. One still running then
# has launched it: it is left running in its own session (setsid where there is one), and counts as opened.
run_opener() {
  local pid i
  if command -v setsid >/dev/null 2>&1; then
    setsid "$@" </dev/null >/dev/null 2>&1 &
  else
    "$@" </dev/null >/dev/null 2>&1 &
  fi
  pid=$!
  for i in $(seq 100); do
    kill -0 "$pid" 2>/dev/null || { wait "$pid"; return; }
    sleep 0.1
  done
  return 0
}

# open_report <report> [--force] — opens the report in the browser, like open-settings: Chrome when
# it is installed, else the default browser (macOS `open`, `xdg-open` elsewhere). In the foreground: a
# backgrounded opener died with the shell of the agent's tool call, and the report never opened. Prints
# "report opened: yes" only once the opener exits 0, and only then sets the marker (cleared when a run
# starts again), which keeps a repeated finish from opening it twice; otherwise "Open the report: <path>".
# open-report passes --force: asked for, it always opens.
open_report() {
  local opener=()
  [ "${TRY_KURA_NO_OPEN:-0}" != 1 ] && [ -f "$1" ] || return 0
  [ "${2:-}" != --force ] && [ -f "$STATE/report-opened" ] && return 0
  if [ -n "${TRY_KURA_OPEN_CMD:-}" ]; then
    opener=("$TRY_KURA_OPEN_CMD")
  elif [ "$(uname -s 2>/dev/null)" = Darwin ] && command -v open >/dev/null 2>&1; then
    if open -Ra "Google Chrome" >/dev/null 2>&1; then opener=(open -a "Google Chrome"); else opener=(open); fi
  elif command -v xdg-open >/dev/null 2>&1; then
    opener=(xdg-open)
  fi
  if [ ${#opener[@]} -gt 0 ] && run_opener "${opener[@]}" "$1"; then
    touch "$STATE/report-opened"
    echo "report opened: yes"
  else
    echo "Open the report: $1"
  fi
}

# --- open-settings ------------------------------------------------------------------
# open_settings_cmd --run-dir <dir> --to off|on — the Kura on/off page (Kura's
# coverage page in Clover) in the user's system browser, at each clover-toggle
# switch: Off before the baseline, back On before the Kura run. Chrome when it is
# installed, else the default browser (macOS `open`; `xdg-open` elsewhere), never
# a browser inside Claude. Once per switch per run dir (.runner/settings-opened-<to>);
# the URL is printed every time, as the fallback. TRY_KURA_NO_OPEN=1 only prints it.
open_settings_cmd() {
  local run_dir="" to=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --run-dir) need_value "$@"; run_dir="${2:-}"; shift 2 ;;
      --to) need_value "$@"; to="${2:-}"; shift 2 ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  case "$to" in off|on) ;; *) echo "try-kura: --to must be off or on" >&2; exit 2 ;; esac
  load_config "$run_dir"
  local url="${CFG_SETTINGS_URL:-}" what
  if [ "$to" = off ]; then
    what="set \"When to intervene\" to Off for the baseline run"
  else
    what="set \"When to intervene\" back On for the Kura run"
  fi
  if [ -z "$url" ]; then
    echo "try-kura: in Clover, open Agentic development → Coding agents → Coverage and $what" >&2
    echo "settings: unknown"
    return 0
  fi
  echo "try-kura: $what: $url" >&2
  echo "settings: $url"
  case "$url" in https://*|http://*) ;; *) warn "not opening $url: not an http(s) URL"; return 0 ;; esac
  [ "${TRY_KURA_NO_OPEN:-0}" = 1 ] && return 0
  [ -f "$STATE/settings-opened-$to" ] && return 0
  local opener=()
  if [ -n "${TRY_KURA_OPEN_CMD:-}" ]; then
    opener=("$TRY_KURA_OPEN_CMD")
  elif [ "$(uname -s 2>/dev/null)" = Darwin ] && command -v open >/dev/null 2>&1; then
    if open -Ra "Google Chrome" >/dev/null 2>&1; then opener=(open -a "Google Chrome"); else opener=(open); fi
  elif command -v xdg-open >/dev/null 2>&1; then
    opener=(xdg-open)
  else
    return 0
  fi
  touch "$STATE/settings-opened-$to"
  "${opener[@]}" "$url" >/dev/null 2>&1 || warn "could not open $url; open it yourself"
}

# --- compete -------------------------------------------------------------------------
# compete --candidates <file> [--timeout-min N] [prepare options] — the default flow: up to 3 candidate tasks
# ([{"title", "source", "key", "task", "contextTarget": {...} or a file}] in a JSON file), each prepared from the same base
# commit (resolved once, by the first prepare) with its own run dir, worktree and branch, its Kura run
# headless and all of them at once, each measured (finish --which with), and the one where Kura did the most
# chosen (score_run.py). The others' worktrees and branches are removed; their scores stay in the winner's
# selection.json. The winner's baseline is left to run next.
# --timeout-min (60) is the limit of the candidates and the baseline together: each candidate gets half of it,
# the baseline what compete left of it (written as the winner's time limit).
# When Kura found nothing in any task it prints "nothing found: ..." and one "task" line each, removes every
# task's worktrees and branches, and names no run dir: there is nothing to compare. "time left: N min" follows, then
# "try again: <options>" for one second round with other tasks (what is left as its --timeout-min, and the tried run
# dirs as --tried, which its winner's selection.json counts but never ranks), or "stop: <why>".
compete_cmd() {
  local candidates="" timeout_min=60 timeout_given=false tried=() pass=() self="${BASH_SOURCE[0]}"
  while [ $# -gt 0 ]; do
    case "$1" in
      --candidates) need_value "$@"; candidates="${2:-}"; shift 2 ;;
      --timeout-min) need_value "$@"; timeout_min="${2:-}"; timeout_given=true; shift 2 ;;
      --tried) need_value "$@"; [ -f "${2:-}/meta.json" ] || die "--tried ${2:-} is not a try-kura run dir"; tried+=(--tried "$2"); shift 2 ;;
      --mode|--model|--allow-tool) need_value "$@"; pass+=("$1" "${2:-}"); shift 2 ;;
      --user-settings|--no-user-settings|--keep-user-memory|--no-prompt-cache|--no-tests) pass+=("$1"); shift ;;
      -h|--help) usage ;;
      *) echo "try-kura: unknown argument: $1" >&2; usage ;;
    esac
  done
  [ -f "$candidates" ] || die "compete needs --candidates <file>"
  case "$timeout_min" in ''|*[!0-9]*|0) die "--timeout-min must be a whole number of minutes" ;; esac
  # An explicit --timeout-min (a second round's time left) wins over TRY_KURA_TIMEOUT_SEC.
  local started=$SECONDS total_sec=$((timeout_min * 60)) work
  [ "$timeout_given" = false ] && [ -n "${TRY_KURA_TIMEOUT_SEC:-}" ] && total_sec="$TRY_KURA_TIMEOUT_SEC"
  local half_sec=$((total_sec > 1 ? total_sec / 2 : 1))
  work="$(mktemp -d "${TMPDIR:-/tmp}/try-kura-compete.XXXXXX")" || die "cannot make a temporary directory"
  # One task file per candidate (task<n>.txt) and its prepare options, one per line (args<n>), at most 3.
  python3 - "$candidates" "$work" <<'PY' || { rm -rf "$work"; die "could not read the candidates in $candidates"; }
import json, os, sys
path, work = sys.argv[1:3]
with open(path, encoding="utf-8") as source:
    found = json.load(source)
if not isinstance(found, list):
    raise SystemExit("not a list")
n = 0
for item in found:
    if n == 3:
        break
    if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("title", "task")):
        continue
    n += 1
    with open(os.path.join(work, "task%d.txt" % n), "w", encoding="utf-8") as out:
        out.write(item["task"].strip() + "\n")
    args = ["--title", item["title"].strip(), "--source", item.get("source") if item.get("source") in ("jira", "text", "suggested") else "suggested"]
    if isinstance(item.get("key"), str) and item["key"].strip():
        args += ["--key", item["key"].strip()]
    # The Clover item the task targets: an object (written to a file prepare copies) or a file already written.
    target = item.get("contextTarget")
    if isinstance(target, dict):
        target_path = os.path.join(work, "target%d.json" % n)
        with open(target_path, "w", encoding="utf-8") as out:
            json.dump(target, out)
        args += ["--context-target", target_path]
    elif isinstance(target, str) and target.strip():
        args += ["--context-target", target.strip()]
    with open(os.path.join(work, "args%d" % n), "w", encoding="utf-8") as out:
        out.write("\n".join(a.replace("\n", " ") for a in args) + "\n")
if n == 0:
    raise SystemExit("no candidate with a title and a task")
PY
  local i base="" dirs=() dir out args=() line strategy="" settings=""
  for i in 1 2 3; do
    [ -f "$work/task$i.txt" ] || continue
    args=()
    while IFS= read -r line; do args+=("$line"); done < "$work/args$i"
    # The first prepare resolves the base commit (origin/HEAD, fetched); the others start from that commit.
    out="$(TRY_KURA_TIMEOUT_SEC="$half_sec" "$self" prepare --task-file "$work/task$i.txt" "${args[@]}" --headless --fresh-plan \
      ${base:+--base "$base"} ${pass[@]+"${pass[@]}"})" || {
      [ -z "$base" ] && { rm -rf "$work"; die "could not prepare the first candidate task"; }
      warn "could not prepare candidate $i; going on without it"
      continue
    }
    dir="$(printf '%s\n' "$out" | sed -n 's/^run dir: //p' | tail -1)"
    [ -n "$dir" ] || continue
    dirs+=("$dir")
    [ -z "$strategy" ] && strategy="$(printf '%s\n' "$out" | sed -n 's/^strategy: //p' | tail -1)"
    [ -z "$settings" ] && settings="$(printf '%s\n' "$out" | sed -n 's/^settings: //p' | tail -1)"
    [ -z "$base" ] && base="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["repo"]["baseCommit"])' "$dir/meta.json")"
  done
  rm -rf "$work"
  [ "${#dirs[@]}" -gt 0 ] || die "no candidate task could be prepared"

  echo "try-kura: running ${#dirs[@]} tasks with Kura at once, headless, at most $((half_sec / 60)) min each (half of the $((total_sec / 60)) min in all), from ${base:0:12}" >&2
  local pids=()
  # Stopping compete stops every Kura run (each runner's own handler then ends its session) before it exits.
  trap 'kill -TERM "${pids[@]}" 2>/dev/null; wait "${pids[@]}" 2>/dev/null; exit 130' INT TERM
  for dir in "${dirs[@]}"; do
    "$self" run --run-dir "$dir" --which with > "$dir/.runner/compete.run.log" 2>&1 &
    pids+=($!)
  done
  for i in "${pids[@]}"; do wait "$i"; done
  trap - INT TERM

  local measured=()
  for dir in "${dirs[@]}"; do
    if [ -f "$dir/.runner/with.exitCode" ] &&
      "$self" finish --run-dir "$dir" --which with > "$dir/.runner/compete.finish.log" 2>&1; then
      measured+=("$dir")
    else
      warn "the Kura run in $dir did not finish ($(tail -1 "$dir/.runner/compete.run.log" 2>/dev/null)); it is not scored"
    fi
  done
  [ "${#measured[@]}" -gt 0 ] || die "no Kura run finished; see .runner/compete.run.log in each run dir: ${dirs[*]}"

  local winner
  out="$(python3 "$SKILL_DIR/scripts/score_run.py" select "${measured[@]}" ${tried[@]+"${tried[@]}"})" || die "could not score the runs"
  printf '%s\n' "$out" | grep -v '^winner: '
  winner="$(printf '%s\n' "$out" | sed -n 's/^winner: //p')"
  # The other tasks' worktrees and branches go (every task's when nothing was found: no winner); their run dirs
  # (and scores) stay.
  for dir in "${dirs[@]}"; do
    [ "$dir" = "$winner" ] && continue
    "$SKILL_DIR/scripts/cleanup.sh" "$dir" > /dev/null 2>&1 || warn "could not remove the worktrees of $dir"
  done
  local left=$((total_sec - (SECONDS - started)))
  [ "$left" -ge 1 ] || left=1
  if [ -z "$winner" ]; then
    for dir in "${dirs[@]}"; do
      [ -f "$dir/score.json" ] ||
        echo "task $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"]["title"])' "$dir/meta.json"): the run did not finish"
    done
    echo "time left: $((left / 60)) min"
    case "$out" in
      "nothing found: Kura could not review"*) echo "stop: Kura could not review any of the tasks, so other tasks would fail the same way" ;;
      *) if [ "${#tried[@]}" -gt 0 ]; then
          echo "stop: other tasks were already tried"
        elif [ "$left" -lt 600 ]; then
          echo "stop: too little time is left for other tasks"
        else
          # Every task tried, finished or not: the second round counts them all.
          for dir in "${dirs[@]}"; do tried+=(--tried "$dir"); done
          echo "try again: --timeout-min $((left / 60))$(printf ' %q' "${tried[@]}")"
        fi ;;
    esac
    return 0
  fi
  # The baseline gets what is left of the total.
  python3 - "$winner/.runner/config.json" "$left" <<'PY' || die "could not set the baseline's time limit"
import json, sys
with open(sys.argv[1]) as f:
    cfg = json.load(f)
cfg["timeoutSec"] = sys.argv[2]
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PY
  echo "base commit: $base"
  echo "strategy: $strategy"
  echo "settings: $settings"
  echo "run dir: $winner"
}

# --- all ----------------------------------------------------------------------------
all_cmd() {
  prepare "$@"
  load_config "$RUN_DIR"
  if [ "$CFG_STRATEGY" = clover-toggle ]; then
    if [ "${CFG_SEED_PLAN:-true}" = false ]; then
      echo "try-kura: clover-toggle required: $CFG_STRATEGY_REASON. The run dir is prepared; run --which with, set \"When to intervene\" to Off in Clover, run --which without, set it back On, then finish." >&2
    else
      echo "try-kura: clover-toggle required: $CFG_STRATEGY_REASON. The run dir is prepared; set \"When to intervene\" to Off in Clover, run --which without, set it back On, run --which with, then finish." >&2
    fi
    exit "$EXIT_TOGGLE"
  fi
  # run_cmd exits on its own for the clover-toggle switch (4) and on errors.
  (run_cmd --run-dir "$RUN_DIR" --which both) || exit $?
  finish_cmd --run-dir "$RUN_DIR"
}

case "${1:-}" in
  prepare) shift; prepare "$@" ;;
  run) shift; run_cmd "$@" ;;
  finish) shift; finish_cmd "$@" ;;
  open-report) shift; open_report_cmd "$@" ;;
  preflight) shift; preflight_cmd "$@" ;;
  all) shift; all_cmd "$@" ;;
  compete) shift; compete_cmd "$@" ;;
  open-settings) shift; open_settings_cmd "$@" ;;
  -h|--help|'') usage ;;
  -*) all_cmd "$@" ;;
  *) echo "try-kura: unknown command: $1" >&2; usage ;;
esac
