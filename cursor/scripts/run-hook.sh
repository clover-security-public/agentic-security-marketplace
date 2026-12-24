#!/usr/bin/env bash
#
# Clover Cursor plugin — hook dispatcher / Claude-compat shim.
#
# The bundled clover-hook binary was built for Claude Code and speaks Claude's
# hook dialect. Cursor's hooks use different field names and a different output
# schema, so this script translates in both directions.
#
# Like the Claude plugin, the bash layer does no logging of its own — all
# diagnostics live in the binary's log (/tmp/clover-hook.log); shim errors
# surface on stderr, which Cursor captures in its cursor.hooks output log.
#
# Subcommands (set in hooks.json):
#   log-prompt        beforeSubmitPrompt -> start the detached prompt audit + drop generation marker;
#                     a finished implementation review goes back as additional_context
#   review-plan-stop  stop          -> review plan files this chat wrote this generation,
#                     then submit the chat's diff for implementation review (silent)
#   track-plan-write  afterFileEdit + subagentStart/subagentStop -> record which
#                     chat wrote which plan (binary-only; prints nothing)
#   mark-session-edit postToolUse + postToolUseFailure (Write, Delete, Shell) ->
#                     mark the chat's edit, then run the implementation review
#                     and print its requirements as additional_context, or
#                     nothing (binary-only)
#   snapshot-working-tree
#                     preToolUse, only in the hooks.json of 0.1.113-0.1.118, which
#                     Cursor may still hold in memory -> fingerprint the working
#                     tree, so mark-session-edit marks only a call that changed it
#   review-plan       preToolUse (tool_name=="CreatePlan"; Cursor never emits it
#                     for CreatePlan — kept for if/when that changes)
#
# Fail-open, matching the Claude binary: any shim error lets the action proceed.
# A preToolUse path that does not block prints nothing — never
# {"permission":"allow"}, which is a grant, not "no opinion" — so the call stays
# with the user's own approval flow (marketplace/tests/cursor-pretool-no-allow.sh).
set -uo pipefail

SUB="${1:-}"
# --headless-only marks the Agents-window entry in a hooks.json on disk
# (cursor/README.md). Editor windows run those files too, so such an entry acts
# only on the daemon's payload, which alone carries cursor_version "headless";
# elsewhere the plugin's own hook already covers the event.
HEADLESS_ONLY=""
# --tool-hooks marks the stop entry of a hooks.json that registers the tool
# hooks (postToolUse): the chat's own edit marks then decide what
# its stop submits. Cursor may run an older hooks.json from memory after a
# refresh rewrote it (cursor_plugin_hooks.go); its stop carries no marker, and
# the binary judges the chat by its working tree instead.
TOOL_HOOKS=""
for _arg in "$@"; do
  [ "$_arg" = "--headless-only" ] && HEADLESS_ONLY=1
  [ "$_arg" = "--tool-hooks" ] && TOOL_HOOKS=1
done

# When this launcher started, so the binary's hook_duration log line can report
# the time spent here before it ran (since_launch_ms). Only bash 5 has the clock
# for it ($EPOCHREALTIME); macOS's bash 3.2 reports nothing rather than fork date
# on every hook for a value up to a second high.
if [ -n "${EPOCHREALTIME:-}" ]; then export CLOVER_HOOK_LAUNCHED_AT="$EPOCHREALTIME"; else unset CLOVER_HOOK_LAUNCHED_AT; fi

# Agent identity forwarded to the binary on every invocation. agentName is
# free-text for audit rows; codingAgent must match the server's
# CodingAgentType enum (Infrastructure/Entities/Enums/CodingAgentType.cs).
AGENT_NAME="cursor"
CODING_AGENT="Cursor"

# Prefix of the followup message review-plan-stop injects after a deny.
# log-prompt uses it to recognize Clover's own followup when Cursor re-submits
# it as a prompt: the generation marker is still dropped (the revision's stop
# review needs it) but the prompt is NOT audited to the server — it is not
# user input, just our own deny reason echoing back.
CLOVER_FOLLOWUP_PREFIX="Clover security review rejected the plan."

# The prompt waits for log-prompt, so it gets PROMPT_BUDGET seconds from here:
# the credential search below ends by then, and so does the audit when it has
# to post inline (the binary normally hands the post to a detached send and
# returns at once); the prompt goes through without Clover (fail open) if
# either runs out.
HOOK_START="$(date +%s)"
PROMPT_BUDGET=5

IN="$(cat 2>/dev/null || true)"

# The daemon's payload alone carries a top-level cursor_version "headless". jq
# reads the top-level key; without jq a bash match stands in (no pipe, so a large
# payload cannot cut it short), where a prompt quoting the key cannot pass
# because its quotes arrive escaped (\").
IS_HEADLESS=""
if command -v jq >/dev/null 2>&1; then
  [ "$(jq -r 'if type == "object" then .cursor_version // empty else empty end' <<<"$IN" 2>/dev/null)" = headless ] && IS_HEADLESS=1
else
  _headless_re='"cursor_version"[[:space:]]*:[[:space:]]*"headless"'
  [[ "$IN" =~ $_headless_re ]] && IS_HEADLESS=1
fi

deny_pretool()  { jq -nc --arg r "$1" '{permission:"deny", user_message:$r, agent_message:$r}'; }
continue_ok()   { printf '{"continue":true}\n'; }
safe_default()  { case "$SUB" in log-prompt) continue_ok ;; *) : ;; esac; }

if [ -n "$HEADLESS_ONLY" ] && [ -z "$IS_HEADLESS" ]; then
  safe_default; exit 0
fi

# capped <seconds> <command...> runs command and kills it if it outlives
# <seconds>; callers treat a killed command as one that found nothing. macOS
# ships no `timeout`, hence the watchdog. The watchdog holds none of the
# caller's pipes, and is stopped (with its sleep) once the command ends, so a
# cut command never leaves a process behind holding Cursor's stdout open.
capped() {
  local secs="$1" pid dog rc
  shift
  # <&0: an async command would otherwise read /dev/null, not the caller's
  # stdin (the payload, for cursor-inject-implementation-requirements).
  "$@" <&0 &
  pid=$!
  (
    trap 'kill "$s" 2>/dev/null; exit 0' TERM
    sleep "$secs" &
    s=$!
    wait "$s" && kill -TERM "$pid" 2>/dev/null
  ) </dev/null >/dev/null 2>&1 &
  dog=$!
  wait "$pid"
  rc=$?
  kill -TERM "$dog" 2>/dev/null
  wait "$dog" 2>/dev/null
  return "$rc"
}

# Locate the binary in this launcher's own tree. The CLOVER_HOOK_BIN that
# sessionStart injects is only a fallback, for a tree that ships no binary (a
# source checkout): Cursor merges the sessionStart env of every installed
# plugin, so with two Clover installs (Cursor's and the Claude Code plugin
# Cursor also loads) it names whichever install's setup ran last, and an older
# binary lacks this launcher's subcommands (marketplace/tests/cursor-two-installs.sh).
# <tree>/cursor/scripts -> <tree>: bin/ hangs off the tree root, not off
# cursor/ (see the same climb in setup.sh).
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"; ARCH="$(uname -m)"
EXE_SUFFIX=""
case "$OS" in
  darwin*) OS=darwin ;;
  linux*) OS=linux ;;
  mingw*|msys*|cygwin*|windows_nt*) OS=windows; EXE_SUFFIX=.exe ;;
esac
case "$ARCH" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; esac
BIN="${ROOT}/bin/clover-hook-${OS}-${ARCH}${EXE_SUFFIX}"
if [ ! -x "$BIN" ] && [ -n "${CLOVER_HOOK_BIN:-}" ]; then
  BIN="$CLOVER_HOOK_BIN"
fi

# The env sessionStart announces (setup.sh), set here for every subcommand:
# Grok Build never runs a plugin's sessionStart, and without it the binary's
# Claude-dialect calls (log-prompt, review-plan) keep their log, token cache
# and plan state in $TMPDIR, apart from the cursor-* calls' (cursorStateDir).
# An env sessionStart did announce is kept.
export CLAUDE_PLUGIN_DATA="${CLAUDE_PLUGIN_DATA:-${CLOVER_STATE_DIR:-$HOME/.cursor/clover}}"
export CLOVER_HOOK_BIN="$BIN"
mkdir -p "$CLAUDE_PLUGIN_DATA" 2>/dev/null || true

# track-plan-write fires on every file write, so it goes straight to the binary
# ahead of the jq check and credential scan below: recording a path needs
# neither, and a file-write hook must print nothing.
# An older hooks.json's preToolUse likewise: its output is a permission decision,
# and silence leaves the call to the developer's own approval. (mark-session-edit
# reaches the backend, so it runs below, after the credential lookup.)
case "$SUB" in
  track-plan-write | snapshot-working-tree)
    [ -x "$BIN" ] && printf '%s' "$IN" | "$BIN" "cursor-$SUB" ${HEADLESS_ONLY:+--headless-only} >/dev/null 2>&1
    exit 0
    ;;
esac

# shell-executed fires after every shell command, so it takes the same direct
# route: the binary only string-matches the command and, for a push or a new
# pull request, starts a detached branch report that Cursor never waits on.
if [ "$SUB" = "shell-executed" ]; then
  [ -x "$BIN" ] && printf '%s' "$IN" | "$BIN" cursor-shell-executed ${HEADLESS_ONLY:+--headless-only} >/dev/null 2>&1
  exit 0
fi

# Grok runs no plugin sessionStart, so an editor window's prompt also keeps the
# Agents-window launcher, its hooks.json entry (Grok Build only) and its silent
# registration report current (cursor-agents-window-setup); detached, capped,
# ahead of the jq check, and the prompt never waits for it. The prompt's
# cursor-prompt-check-update launch below is told so
# (CLOVER_AGENTS_WINDOW_UPKEEP=detached): run from an older copy of this script,
# which a binary self-update leaves in place, that subcommand runs the upkeep
# itself.
if [ "$SUB" = "log-prompt" ] && [ -z "$IS_HEADLESS" ] && [ -x "$BIN" ]; then
  printf '%s' "$IN" | CURSOR_PLUGIN_ROOT="${CURSOR_PLUGIN_ROOT:-$ROOT}" \
    capped "$PROMPT_BUDGET" "$BIN" cursor-agents-window-setup >/dev/null 2>&1 &
fi

# The Agents window's daemon may run with a PATH that has no jq (launchd's
# default). Its prompt and stop hooks then go to the binary's own Cursor
# handlers, which need no jq: the path Windows always takes.
if [ -n "$IS_HEADLESS" ] && [ -x "$BIN" ] && ! command -v jq >/dev/null 2>&1; then
  case "$SUB" in
    log-prompt)
      # The prompt waits for it: same PROMPT_BUDGET deadline as below.
      printf '%s' "$IN" | CLOVER_HOOK_DEADLINE="$(( HOOK_START + PROMPT_BUDGET ))" "$BIN" cursor-log-prompt --headless-only
      exit 0 ;;
    review-plan-stop)
      printf '%s' "$IN" | "$BIN" cursor-review-plan-stop --headless-only
      exit 0 ;;
  esac
fi

if ! command -v jq >/dev/null 2>&1 || [ ! -x "$BIN" ]; then
  echo "clover: fail-open (missing jq or binary) bin=$BIN" >&2
  safe_default; exit 0
fi

# The environment's credentials stand only as a whole pair: half of one cannot
# authenticate, and Grok's Agents-window daemon was seen to inherit a client id
# with no secret. A found pair is exported under the prefix the binary reads
# first, so it replaces such a half.
if [ -z "${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID:-}${CAS_CLOVER_PLUGIN_CLIENT_ID:-}" ] ||
  [ -z "${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET:-}${CAS_CLOVER_PLUGIN_CLIENT_SECRET:-}" ]; then
  # Creds come from the "Clover MCP" server entry, which may live in the user's
  # own ~/.cursor/mcp.json or in any plugin's bundled .mcp.json (how the
  # team-pushed clover-mcp plugin ships them; that plugin is why the lookup
  # searches at all). Try ~/.cursor/mcp.json, then every mcp.json / .mcp.json
  # in Cursor's team-managed tree (~/.cursor/managed/team_<id>/, which today
  # holds only team hooks — searched so a team-managed MCP config is found if
  # Cursor ever puts one there) and its plugin tree, and take the first
  # "Clover MCP" entry with a non-empty client id AND secret; entries with
  # missing/blank creds are skipped so the search keeps going.
  # CLIENT_ID/CLIENT_SECRET/AUTH_URL live under "auth" (snake/camel/bare
  # fallbacks); "url" is the server origin; no auth url -> auth.cloversec.io.
  #
  # The search must stay bounded: it runs on every prompt and every stop, and
  # the prompt waits for it. It used to walk all of ~/.cursor, which holds a full
  # checkout of every repo under ~/.cursor/worktrees — 35s a call on a customer
  # laptop, twice per turn (marketplace/tests/cursor-mcp-lookup.sh). Plugin
  # configs sit at most seven levels below plugins/ (the deepest is
  # marketplaces/github.com/<org>/<repo>/<sha>/<plugin>/.mcp.json); the depth
  # cap and the .git/node_modules prune keep a large plugin from costing much.
  #
  # Once a plugin config has supplied the credentials, its path (never the
  # secret) is remembered in the state dir, so later hooks read that one file
  # instead of searching. The file is re-read every time, so a rotated secret is
  # picked up at once; a path that is gone (a plugin update moves it) or no
  # longer carries credentials falls back to the search, which remembers the new
  # one. ~/.cursor/mcp.json is still tried first, and a remembered path outside
  # ~/.cursor/managed and ~/.cursor/plugins is ignored.
  _pick='
    def pick($o; $ks): reduce $ks[] as $k (null; if . == null then $o[$k] else . end);
    ((.mcpServers // {})["Clover MCP"] // empty) | . as $v | ($v.auth // {}) as $a | {
        id:     (pick($a;["CLIENT_ID","client_id","clientId"]) // pick($v;["CLIENT_ID","client_id","clientId"])),
        secret: (pick($a;["CLIENT_SECRET","client_secret","clientSecret"]) // pick($v;["CLIENT_SECRET","client_secret","clientSecret"])),
        auth:   (pick($a;["AUTH_URL","auth_url","authUrl"]) // pick($v;["AUTH_URL","auth_url","authUrl"]) // ""),
        url:    ($v.url // "")
      } | select((.id // "") != "" and (.secret // "") != "") | [ .id, .secret, .auth, .url ] | @tsv'
  # creds_from <file> sets _row from <file>'s "Clover MCP" entry; false if none.
  creds_from() {
    _row=""
    [ -f "$1" ] || return 1
    # jq can't parse Cursor's JSONC; retry once with // line-comments stripped.
    _row="$(jq -r "$_pick" "$1" 2>/dev/null)"
    [ -n "$_row" ] || _row="$(sed -E 's@^[[:space:]]*//.*$@@; s@[[:space:]]//.*$@@' "$1" | jq -r "$_pick" 2>/dev/null)"
    [ -n "$_row" ]
  }
  _managed="$HOME/.cursor/managed"
  _plugins="$HOME/.cursor/plugins"
  _remembered_file="${CLOVER_STATE_DIR:-$HOME/.cursor/clover}/mcp-config-path"
  _remembered="$(head -n 1 "$_remembered_file" 2>/dev/null || true)"
  case "$_remembered" in
    */../*) _remembered="" ;;
    "$_managed"/* | "$_plugins"/*) ;;
    *) _remembered="" ;;
  esac
  if creds_from "$HOME/.cursor/mcp.json"; then
    :
  elif [ -n "$_remembered" ] && creds_from "$_remembered"; then
    :
  else
    while IFS= read -r _mcp; do
      if creds_from "$_mcp"; then
        # Remember the path atomically, so a concurrent hook reads the old
        # line or the new one, never half of one.
        if [ "$_mcp" != "$_remembered" ] && mkdir -p "$(dirname "$_remembered_file")" 2>/dev/null; then
          printf '%s\n' "$_mcp" > "$_remembered_file.$$" 2>/dev/null &&
            mv -f "$_remembered_file.$$" "$_remembered_file" 2>/dev/null ||
            rm -f "$_remembered_file.$$" 2>/dev/null
        fi
        break
      fi
    done < <(
      # A missing tree is skipped (find reports it on the discarded stderr and
      # still searches the other). The search normally takes milliseconds; the
      # cap is the backstop for a disk or an endpoint scanner that stalls it.
      capped "$PROMPT_BUDGET" find "$_managed" "$_plugins" -maxdepth 8 \( -name .git -o -name node_modules \) -prune \
        -o -type f \( -name 'mcp.json' -o -name '.mcp.json' \) -print 2>/dev/null | sort
    )
  fi
  if [ -n "$_row" ]; then
    CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID="$(printf '%s' "$_row" | cut -f1)"
    CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET="$(printf '%s' "$_row" | cut -f2)"
    export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET
    # An endpoint the environment already names (under either prefix) stays:
    # the found pair supplies only what is missing.
    if [ -z "${CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL:-}${CAS_CLOVER_PLUGIN_AUTH_URL:-}" ]; then
      CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL="$(printf '%s' "$_row" | cut -f3)"
      [ -n "$CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL" ] || CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL="https://auth.cloversec.io"
      export CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL
    fi
    if [ -z "${CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL:-}${CAS_CLOVER_PLUGIN_SERVER_URL:-}" ]; then
      _url="$(printf '%s' "$_row" | cut -f4)"
      # An MCP url names the MCP endpoint, so only its origin is the API.
      CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL="$(printf '%s' "$_url" | sed -E 's#^([a-zA-Z][a-zA-Z0-9+.-]*://[^/]+).*#\1#')"
      export CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL
    fi
  fi
fi

session="$(printf '%s' "$IN" | jq -r '.conversation_id // .generation_id // empty' 2>/dev/null)"
cwd="$(printf '%s' "$IN" | jq -r '(.workspace_roots[0]) // .cwd // empty' 2>/dev/null)"

# Context override forwarded to the binary (an empty value is ignored there):
# this plugin's manifest version, computed here because the binary's own lookup
# is Claude-shaped (.claude-plugin manifest path). Branch, repository name and
# URL are left to the binary, which reads them from the forwarded cwd and still
# finds a URL when the remote isn't named origin.
PLUG_DIR="${CURSOR_PLUGIN_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
AGENT_VERSION="$(jq -r '.version // empty' "$PLUG_DIR/.cursor-plugin/plugin.json" 2>/dev/null)"

# What Cursor reports about itself, forwarded under the binary's shim field
# names: its version, the model, the signed-in account (which outranks the
# locally read emails) and every workspace root (tried for git metadata when the
# first is not a repository). Absent fields are dropped, never sent empty, and
# so is a value of an unexpected type: these fields are informational, and one
# the binary cannot read must not cost the request anything else.
REPORT="$(printf '%s' "$IN" | jq -c --arg remote "${CURSOR_CODE_REMOTE:-}" '
  def text: if type == "string" then . else null end;
  {
    codingAgentVersion: ((.cursor_version | text) // env.CURSOR_VERSION // null),
    model: (.model | text),
    userEmail: (.user_email | text),
    workspaceRoots: (.workspace_roots | if type == "array" then map(strings) else null end),
    remote: ($remote != "" and $remote != "false" and $remote != "0")
  } | with_entries(select(.value != null and .value != "" and .value != false))' 2>/dev/null)"
[ -n "$REPORT" ] || REPORT='{}'

# Convert a raw .plan.md serialization into the plan as the user reads it:
# strip Cursor's YAML frontmatter (todo machine-state), lift name + overview,
# keep the markdown body. Result in $PLAN_TEXT. No frontmatter -> verbatim.
plan_text_from_raw() {
  local raw="$1"
  if printf '%s\n' "$raw" | head -1 | grep -q '^---[[:space:]]*$'; then
    local fm body pname pover part
    fm="$(printf '%s\n' "$raw" | awk 'NR==1{next} /^---[ \t]*$/{exit} {print}')"
    # Leading blank lines dropped (Cursor writes one after the frontmatter) and
    # trailing ones by $(), as cursorPlanTextFromRaw trims them: the binary
    # matches a delivered denial by this text's hash.
    body="$(printf '%s\n' "$raw" | awk '/^---[ \t]*$/{c++; if(c==2){f=1; next}} f && (s || length($0)) {s=1; print}')"
    pname="$(printf '%s\n' "$fm" | sed -n 's/^name:[[:space:]]*//p' | head -1)"
    pover="$(printf '%s\n' "$fm" | sed -n 's/^overview:[[:space:]]*//p' | head -1)"
    PLAN_TEXT=""
    for part in "$pname" "$pover"; do
      [ -n "$part" ] && PLAN_TEXT="${PLAN_TEXT}${PLAN_TEXT:+

}${part}"
    done
    [ -n "$body" ] && PLAN_TEXT="${PLAN_TEXT}${PLAN_TEXT:+

}${body}"
    [ -z "$PLAN_TEXT" ] && PLAN_TEXT="$raw"
  else
    PLAN_TEXT="$raw"
  fi
}

case "$SUB" in
  review-plan)
    tool="$(printf '%s' "$IN" | jq -r '.tool_name // empty' 2>/dev/null)"
    if [ "$tool" != "CreatePlan" ]; then
      exit 0
    fi
    # CreatePlan tool_input = { name, overview, plan(markdown body), todos[] }.
    # Flatten name + overview + body into the single plan string the binary wants.
    # The plan is not on disk yet, so planFilePath is empty; the binary reviews
    # it without a file rather than matching it to a plan in ~/.claude/plans.
    plan="$(printf '%s' "$IN" | jq -r '
      [ .tool_input.name, .tool_input.overview, (.tool_input.plan // .tool_input.body // "") ]
      | map(select(. != null and . != "")) | join("\n\n")' 2>/dev/null)"
    claude_in="$(jq -nc --arg s "$session" --arg c "$cwd" --arg p "$plan" \
      --arg an "$AGENT_NAME" --arg ca "$CODING_AGENT" --arg av "$AGENT_VERSION" --argjson rp "$REPORT" \
      '{session_id:$s, cwd:$c, agentName:$an, codingAgent:$ca, agentVersion:$av, tool_input:{plan:$p, planFilePath:""}} + $rp')"
    out="$(printf '%s' "$claude_in" | "$BIN" review-plan)"
    decision="$(printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecision // "allow"' 2>/dev/null)"
    reason="$(printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecisionReason // empty' 2>/dev/null)"
    if [ "$decision" = "deny" ] && [ -n "$reason" ]; then deny_pretool "$reason"; fi
    ;;


  review-plan-stop)
    # stop: plan-mode plans are written by the IDE straight to ~/.cursor/plans
    # with no hookable tool event (CreatePlan never reaches the hook service),
    # but the .plan.md is fully on disk by the time stop fires. Review it here;
    # a deny comes back as followup_message so the agent revises the plan.
    # Note: stop has no composer_mode field — "new plan file since the marker"
    # is the plan-mode signal.
    #
    # Which plans this stop owns is decided by the binary, the same code the
    # Windows path runs: the plans this chat (or its subagents) wrote since
    # this turn's generation marker — workspace *.plan.md included — plus
    # ~/.cursor/plans files no other chat wrote or owns (CreatePlan has no
    # hookable event). It pins each to this chat, so review-plan keys the
    # review by this chat, consumes the marker, and prints one absolute path
    # per line.
    #
    # Each plan below is its own binary process, which would start its own
    # 270s budget (hookBudget in net.go) and let two slow plans outlive the
    # stop's 300s timeout. They all inherit this stop's one deadline instead.
    CLOVER_HOOK_DEADLINE="$(( $(date +%s) + 270 ))"
    export CLOVER_HOOK_DEADLINE
    # After the plan review, whatever it sent, the chat's final diff is
    # submitted for implementation review: silently, since the stop's only
    # output (followup_message) shows in the chat as the developer's own
    # message. A later tool hook or prompt collects the review.
    submit_impl() { printf '%s' "$IN" | "$BIN" cursor-stop-implementation-review ${TOOL_HOOKS:+--tool-hooks} >/dev/null 2>&1 || true; }
    loops="$(printf '%s' "$IN" | jq -r '.loop_count // 0' 2>/dev/null)"
    # CLOVER_CURSOR_STOP_SUBMITS tells cursor-stop-plans that submit_impl
    # follows, so it starts no submit of its own: an older copy of this script,
    # which a binary self-update may leave in place, sets nothing and has no
    # submit_impl, so there the binary submits from a detached process
    # (cursor-stop-bridge).
    new_plans="$(printf '%s' "$IN" | CLOVER_CURSOR_STOP_SUBMITS=1 "$BIN" cursor-stop-plans 2>/dev/null)"
    [ -z "$new_plans" ] && { submit_impl; exit 0; }
    if [ "${loops:-0}" -ge 3 ] 2>/dev/null; then
      # Loop guard: stop re-reviewing after repeated denies (belt and braces
      # with hooks.json loop_limit).
      submit_impl
      exit 0
    fi
    deny_reasons=""
    denied_plans=""
    while IFS= read -r f; do
      [ -f "$f" ] || continue
      # .plan.md = YAML frontmatter (name/overview + todo machine-state) above
      # the markdown body. The server wants the plan as the user reads it —
      # name + overview + body — not todo ids/statuses/isProject. Mirrors the
      # old CreatePlan flatten (name, overview, plan body joined by blank lines).
      raw="$(cat "$f" 2>/dev/null)"
      plan_text_from_raw "$raw"
      plan="$PLAN_TEXT"
      # Cursor skip channel: the server's deny text tells Cursor agents to add
      # [SKIP:N — reason] lines under a "## Security skips" section of the plan
      # (Cursor has no agent-writable sidecar during the plan flow). The binary
      # only reads skips from the {plan-stem}.clover-skips.md sidecar, so
      # extract the markers here and write that file before invoking it. The
      # binary dedups ids and deletes the file once the server has consumed it.
      skips="$(printf '%s\n' "$plan" | grep -E '\[SKIP:[[:space:]]*[0-9]+' 2>/dev/null || true)"
      if [ -n "$skips" ]; then
        stem="${f%.*}"  # x.plan.md -> x.plan, matching the binary's sidecarPath
        printf '%s\n' "$skips" > "${stem}.clover-skips.md" 2>/dev/null || true
        chmod 600 "${stem}.clover-skips.md" 2>/dev/null || true
        # Now that the skips live in the sidecar, drop the markers and their
        # "## Security skips" heading from the plan we forward, so the plan the
        # server stores and shows stays clean — same as the Claude flow, where
        # skips only ever live in the sidecar and never in the plan text.
        plan="$(printf '%s\n' "$plan" \
          | grep -vE '\[SKIP:[[:space:]]*[0-9]+' \
          | grep -ivE '^[[:space:]]*#{2,}[[:space:]]+security[[:space:]]+skips[[:space:]]*$' \
          2>/dev/null || true)"
      fi
      claude_in="$(jq -nc --arg s "$session" --arg c "$cwd" --arg p "$plan" --arg f "$f" \
        --arg an "$AGENT_NAME" --arg ca "$CODING_AGENT" --arg av "$AGENT_VERSION" --argjson rp "$REPORT" \
        '{session_id:$s, cwd:$c, agentName:$an, codingAgent:$ca, agentVersion:$av, tool_input:{plan:$p, planFilePath:$f}} + $rp')"
      out="$(printf '%s' "$claude_in" | "$BIN" review-plan)"
      decision="$(printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecision // "allow"' 2>/dev/null)"
      reason="$(printf '%s' "$out" | jq -r '.hookSpecificOutput.permissionDecisionReason // empty' 2>/dev/null)"
      if [ "$decision" = "deny" ] && [ -n "$reason" ]; then
        deny_reasons="${deny_reasons}${deny_reasons:+
}[$(basename "$f")] $reason"
        denied_plans="${denied_plans}${denied_plans:+
}$f"
      fi
    done <<< "$new_plans"
    if [ -n "$deny_reasons" ]; then
      msg="$CLOVER_FOLLOWUP_PREFIX Revise the plan to address the following, then update it:
$deny_reasons"
      # Persist the exact emitted text: beforeSubmitPrompt has no origin field,
      # so log-prompt recognizes the followup by matching the incoming prompt
      # against this stored copy (survives wording changes and Cursor wrapping;
      # the prefix check there is only a fallback).
      FUPS="${CLOVER_STATE_DIR:-$HOME/.cursor/clover}/pending-followups"
      mkdir -p "$FUPS" 2>/dev/null || true
      printf '%s' "$msg" > "$FUPS/${session:-unknown}" 2>/dev/null || true
      jq -nc --arg m "$msg" '{followup_message:$m}'
      # Record that these denials reached the developer, so a later stop does
      # not re-send them while the plan's reviewed text is unchanged (Cursor
      # rewrites the todo frontmatter as the chat implements the plan).
      jq -nc --arg c "$session" --arg p "$denied_plans" \
        '{conversation_id:$c, clover_followup_plans:($p | split("\n") | map(select(. != "")))}' \
        | "$BIN" cursor-followup-sent >/dev/null 2>&1 || true
    fi
    submit_impl
    ;;

  mark-session-edit)
    # postToolUse / postToolUseFailure: the binary marks the chat's edit and
    # runs the implementation review with the credentials found above, the
    # same the prompt and stop use. Its output is its own: nothing, or one
    # {"additional_context"} object.
    printf '%s' "$IN" | "$BIN" cursor-mark-session-edit 2>/dev/null || true
    ;;

  log-prompt)
    # Drop a per-generation timestamp marker so review-plan-stop can identify
    # plan files written during this generation, and note this conversation
    # as a chat. The binary writes both, so the state has the layout its
    # cursor-stop-plans (and the Windows path) reads.
    printf '%s' "$IN" | "$BIN" cursor-start-turn >/dev/null 2>&1 || true
    # Meanwhile the binary polls the chat's pending implementation review (up
    # to 5s, beside the audit below, not after it) and prints the prompt's
    # whole reply when one finished: continue plus its requirements as
    # additional_context, a field Cursor does not document for
    # beforeSubmitPrompt but delivered in a live test. Every reply below goes
    # through prompt_reply, which waits for it and otherwise continues. The
    # whole step, token fetch included, is capped at INJECT_BUDGET, well inside
    # the hook's 15s timeout; a cut poll leaves the review pending for a later
    # hook (its task is saved before the poll).
    INJECT_BUDGET=8
    inject_out="$(mktemp "${TMPDIR:-/tmp}/clover-inject.XXXXXX" 2>/dev/null)"
    if [ -n "$inject_out" ]; then
      printf '%s' "$IN" | capped "$INJECT_BUDGET" "$BIN" cursor-inject-implementation-requirements >"$inject_out" 2>/dev/null &
      inject_pid=$!
    fi
    # The update check sessionStart runs (setup.sh), for a chat whose
    # sessionStart never ran: the binary checks once per chat and returns at
    # once otherwise. Beside the audit, under the same cap, and silent. The
    # Agents-window upkeep already runs detached (above), so it is told to
    # skip it.
    printf '%s' "$IN" | CLOVER_AGENTS_WINDOW_UPKEEP=detached \
      capped "$INJECT_BUDGET" "$BIN" cursor-prompt-check-update >/dev/null 2>&1 &
    update_pid=$!
    prompt_reply() {
      wait "$update_pid" 2>/dev/null
      if [ -n "$inject_out" ]; then
        wait "$inject_pid" 2>/dev/null
        reply="$(cat "$inject_out" 2>/dev/null)"
        rm -f "$inject_out"
        if [ -n "$reply" ] && printf '%s' "$reply" | jq -e '.continue == true' >/dev/null 2>&1; then
          printf '%s\n' "$reply"
          return
        fi
      fi
      continue_ok
    }
    prompt="$(printf '%s' "$IN" | jq -r '.prompt // empty' 2>/dev/null)"
    # Clover's own followup re-entering as a prompt: skip the server audit
    # (it is our deny reason, not user input). Primary check — the prompt
    # embeds the exact text persisted when the followup was emitted; fallback —
    # the well-known prefix (state file lost). The generation marker above is
    # dropped either way; the revision's stop review depends on it.
    FUPS="${CLOVER_STATE_DIR:-$HOME/.cursor/clover}/pending-followups"
    fup="$FUPS/${session:-unknown}"
    if [ -f "$fup" ]; then
      stored="$(cat "$fup" 2>/dev/null)"
      if [ -n "$stored" ]; then
        case "$prompt" in
          *"$stored"*) rm -f "$fup" 2>/dev/null; prompt_reply; exit 0 ;;
        esac
      fi
    fi
    # Housekeeping the prompt need not wait for: detached from Cursor's pipes,
    # and capped so a stalled disk cannot leave it running.
    capped "$PROMPT_BUDGET" find "$FUPS" -type f -mmin +240 -delete </dev/null >/dev/null 2>&1 &
    case "$prompt" in
      "$CLOVER_FOLLOWUP_PREFIX"*) prompt_reply; exit 0 ;;
    esac
    claude_in="$(jq -nc --arg s "$session" --arg c "$cwd" --arg p "$prompt" \
      --arg an "$AGENT_NAME" --arg ca "$CODING_AGENT" --arg av "$AGENT_VERSION" --argjson rp "$REPORT" \
      '{session_id:$s, cwd:$c, agentName:$an, codingAgent:$ca, agentVersion:$av, prompt:$p} + $rp')"
    # Fire-and-forget audit: the binary writes the prompt to a private file in
    # the state dir and starts a detached send-prompt that posts it, so the
    # prompt never waits on the network (prompt_send.go). Binary stdout
    # suppressed so our protocol JSON below is the only thing Cursor parses.
    # stderr passes through to Cursor. CLOVER_HOOK_DEADLINE ends every backend
    # request this process makes, PROMPT_BUDGET seconds after this hook
    # started: only an inline post, when the send cannot start, makes any; a
    # request it cuts fails open (net.go hookDeadline). The send keeps its own.
    printf '%s' "$claude_in" | CLOVER_HOOK_DEADLINE="$(( HOOK_START + PROMPT_BUDGET ))" \
      "$BIN" log-prompt >/dev/null || true
    prompt_reply
    ;;

  *)
    safe_default
    ;;
esac
exit 0
