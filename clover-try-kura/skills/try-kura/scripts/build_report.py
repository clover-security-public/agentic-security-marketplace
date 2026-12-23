#!/usr/bin/env python3
"""Builds the try-kura before/after report.

Usage: python3 build_report.py <run-dir>

Reads meta.json, task.md, {without,with}.jsonl, {without,with}.timing.tsv and
{without,with}.diff from the run dir (layout in the try-kura run-directory contract), writes
<run-dir>/report.html and prints its path. Only meta.json is required: a run
that crashed or timed out may leave a partial stream and no diff, and the page
shows that state.

Everything read from the run dir is untrusted. It reaches the page only as JSON
inside <script type="application/json">, with <, >, &, U+2028 and U+2029
escaped, and the page script renders it through textContent alone.
"""
import base64
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kura_log  # noqa: E402
import score_run  # noqa: E402

RUN_NAMES = ("without", "with")
RUN_LABELS = {"without": "Without Kura", "with": "With Kura"}
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_template.html")
DATA_MARKER = "__KURA_DATA__"
HASH_MARKER = "__KURA_SCRIPT_HASH__"
APP_SCRIPT_PATTERN = re.compile(r'<script id="app">(.*?)</script>', re.S)

# Text Kura's backend and binary put in every deny and requirements message
# (its first plan denial, and the code review requirements header).
PLAN_REQUIREMENTS_HEADER = "Security requirements to address:"
# The second and later denies of one plan (Kura's backend).
PLAN_FOLLOW_UP_HEADER = "Still missing (id values are stable"
PLAN_HEADERS = (PLAN_REQUIREMENTS_HEADER, PLAN_FOLLOW_UP_HEADER)
KURA_SIGNATURES = PLAN_HEADERS + ("Clover found security requirements",)
KURA_WORD = re.compile(r"\bClover\b")
# Kura's Claude Code plugin names (marketplace build and local build).
KURA_PLUGIN_NAMES = ("clover", "clover-local")
# A hook command that runs Kura: its binary, or a script under the plugin's cache dir.
KURA_COMMAND = re.compile(r"clover-hook|(?:^|[/\\])clover(?:-local)?[/\\]|\$\{CLAUDE_PLUGIN_ROOT\}/claude/scripts/run-hook\.sh")
# Fields a hook event may use to name the plugin or command that produced it.
HOOK_PLUGIN_FIELDS = ("plugin", "plugin_name", "pluginName", "plugin_id", "pluginId", "plugin_source", "pluginSource")
HOOK_COMMAND_FIELDS = ("command", "hook_command", "hookCommand", "script")
# What Claude Code puts in front of a hook's deny when it hands it to the model.
HOOK_ERROR_PREFIX = re.compile(r"^\s*(?:Error:\s*)?[A-Za-z]+(?::[\w.-]+)? hook error:")

PLAN_FILE_TOOLS = ("Edit", "Write", "MultiEdit")
STOP_EVENTS = ("Stop", "SubagentStop")
HOOK_LABELS = {
    "plan_review": "Plan review",
    "plan_file_review": "Plan file review",
    "implementation_review": "Implementation review",
    "other": "Hook",
}
STRATEGIES = ("per-run-settings", "clover-toggle")
# Where the runner tells Claude Code to keep plans, relative to each run's worktree.
DEFAULT_PLANS_DIRECTORY = ".try-kura/plans"
# Run dirs made before the skill was renamed from kura-try stay readable.
LEGACY_PLANS_DIRECTORY = ".kura-try/plans"
# Files Kura keeps next to a plan: the requirements it raised and the agent's skip reasons. Not plans.
REQUIREMENTS_SIDECAR = ".clover-requirements.md"
PLAN_SIDECARS = (REQUIREMENTS_SIDECAR, ".clover-skips.md")

MAX_PATCH_CHARS_PER_FILE = 200_000
MAX_PATCH_CHARS_PER_RUN = 3_000_000
MAX_PLAN_FILE_CHARS = 500_000
PLAN_DIFF_CONTEXT = 3
STATUS_DETAIL_LIMIT = 600


class ReportError(Exception):
    pass


# --- URLs ---------------------------------------------------------------------

def safe_http_url(value):
    """Returns value when it is an absolute http(s) URL with a host, else None."""
    if not isinstance(value, str) or value != value.strip() or not value:
        return None
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return None
    return value


# --- stream-json ----------------------------------------------------------------

def read_stream(path):
    """Returns (events, unreadable line count, each event's 0-based line index); None events when the file is absent.

    Lines split on \\n only, as the runner counts them in <run>.timing.tsv.
    """
    if not os.path.isfile(path):
        return None, 0, []
    events, unreadable, lines = [], 0, []
    with open(path, "rb") as stream:
        for index, raw in enumerate(stream):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                unreadable += 1
                continue
            if isinstance(event, dict):
                events.append(event)
                lines.append(index)
            else:
                unreadable += 1
    return events, unreadable, lines


# --- interactive sessions -------------------------------------------------------

# Attachments an interactive session records for a hook that ran.
HOOK_ATTACHMENTS = ("hook_success", "hook_non_blocking_error", "hook_blocking_error", "hook_cancelled")


def _human_text(message):
    """The text a person typed, from a user message; None for tool results and anything else."""
    content = (message or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and content and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
        text = "\n".join(str(b.get("text") or "") for b in content)
    else:
        return None
    text = text.strip()
    # Slash commands and their output come back as tagged text, not as something the person wrote.
    return text if text and not text.startswith("<") else None


def interactive_events(entries):
    """(stream-json-shaped events, the person's messages) from an interactive session transcript.

    An interactive session (~/.claude/projects/<dir>/<session>.jsonl) keeps the
    same user and assistant messages as stream-json, records hooks as
    attachments and its cost in cost-state entries, and has no init or result
    event. The events here carry what extract_events reads; the first person
    message is the task prompt, so it is not one of the messages.
    """
    events, user_messages, times, message_ids = [], [], [], set()
    session, cost = None, None
    task_seen = False
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("isSidechain") is True:
            continue
        kind = entry.get("type")
        if session is None and isinstance(entry.get("sessionId"), str):
            session = entry["sessionId"]
            events.append({"type": "system", "subtype": "init", "session_id": session})
        if isinstance(entry.get("timestamp"), str) and kind in ("user", "assistant", "attachment"):
            times.append(entry["timestamp"])
        if kind == "assistant" and isinstance(entry.get("message"), dict):
            events.append({"type": "assistant", "message": entry["message"]})
            if entry["message"].get("id"):
                message_ids.add(entry["message"]["id"])
        elif kind == "user" and isinstance(entry.get("message"), dict):
            events.append({"type": "user", "message": entry["message"]})
            text = None if entry.get("isMeta") else _human_text(entry["message"])
            if text is not None:
                if task_seen:
                    user_messages.append({"text": text, "at": entry.get("timestamp")})
                task_seen = True
        elif kind == "attachment" and isinstance(entry.get("attachment"), dict) \
                and entry["attachment"].get("type") in HOOK_ATTACHMENTS:
            hook = entry["attachment"]
            exit_code = hook.get("exitCode")
            try:
                exit_code = int(exit_code) if exit_code is not None else None
            except (TypeError, ValueError):
                exit_code = None
            events.append({"type": "system", "subtype": "hook_response", "hook_id": entry.get("uuid"),
                           "hook_name": hook.get("hookName"), "hook_event": hook.get("hookEvent"),
                           "stdout": hook.get("stdout") or "", "stderr": hook.get("stderr") or "",
                           "exit_code": exit_code, "command": hook.get("command")})
        elif kind == "cost-state":
            cost = entry
    started, ended = (_parse_time(times[0]), _parse_time(times[-1])) if times else (None, None)
    result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": len(message_ids)}
    if started is not None and ended is not None and ended >= started:
        result["duration_ms"] = int((ended - started).total_seconds() * 1000)
    if cost is not None:
        if _number(cost.get("totalCostUSD")) is not None:
            result["total_cost_usd"] = cost["totalCostUSD"]
        if isinstance(cost.get("modelUsage"), dict):
            result["modelUsage"] = cost["modelUsage"]
    if events:
        events.append(result)
    return events, user_messages


def read_timing(path):
    """{line index: epoch ms} from a runner timing file (rows "<index>\\t<ms>"); None when the file is absent."""
    if not os.path.isfile(path):
        return None
    timing = {}
    with open(path, encoding="utf-8", errors="replace") as timing_file:
        for row in timing_file:
            match = re.match(r"^(\d+)\t(\d+)\s*$", row)
            if match:
                timing.setdefault(int(match.group(1)), int(match.group(2)))
    return timing


def _union_ms(intervals):
    """Wall time covered by (start, end) intervals, overlaps counted once."""
    total, reach = 0, None
    for start, end in sorted(intervals):
        if reach is None or start > reach:
            total += end - start
            reach = end
        elif end > reach:
            total += end - reach
            reach = end
    return total


def load_hook_sources(meta):
    """meta.hookSources (what each loaded source registers: {source, event, matcher}) or None for older runs."""
    entries = meta.get("hookSources")
    if not isinstance(entries, list):
        return None
    return [{"source": entry["source"], "event": entry["event"],
             "matcher": entry.get("matcher") if isinstance(entry.get("matcher"), str) else None}
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("source"), str) and isinstance(entry.get("event"), str)]


def _matcher_matches(matcher, target):
    """Claude Code's hook matcher: none, "" or "*" match everything, else a regex over the whole target."""
    if matcher in (None, "", "*") or not target:
        return True
    try:
        return re.fullmatch(matcher, target) is not None
    except re.error:
        return matcher == target


def registry_owner(hook_name, hook_sources, kura_active):
    """Whose hook a hook_name ("PreToolUse:Write", "Stop") is, by what each source registers.

    "kura" when only Kura registers a matching hook, "shared" when Kura and
    another source do (the stream does not say which one ran), else "other".
    Kura's entries count only in a run where Kura was loaded.
    """
    event, _, target = str(hook_name or "").partition(":")
    matching = {entry["source"] == "kura" for entry in hook_sources
                if entry["event"] == event and _matcher_matches(entry["matcher"], target)}
    kura, others = kura_active and True in matching, False in matching
    return ("shared" if others else "kura") if kura else "other"


def hook_wait(events, lines, timing, hook_owners, registry_owner_of=None):
    """Wall time the run spent in Kura's hooks, in hooks Kura shares with another source, and in other hooks.

    A hook runs from its hook_started line to the hook_response line with the
    same hook_id, timed from when the lines arrived. A hook missing either
    event, or a timing row for either line, is left out; hooks that overlap
    count once. hook_owners ({hook_id: "kura" | "other"}, from extract_events)
    holds the hooks the stream itself attributes; the rest go by
    registry_owner_of(hook_name) when the run recorded its hook sources, else
    count as other. None without timing.
    """
    if timing is None:
        return None
    started = {}
    intervals = {"kura": [], "shared": [], "other": []}
    for event, line in zip(events, lines):
        hook_id = event.get("hook_id")
        if event.get("type") != "system" or not isinstance(hook_id, str):
            continue
        if event.get("subtype") == "hook_started":
            started.setdefault(hook_id, timing.get(line))
        elif event.get("subtype") == "hook_response":
            start, end = started.pop(hook_id, None), timing.get(line)
            if start is None or end is None or end < start:
                continue
            owner = hook_owners.get(hook_id) or (registry_owner_of(event.get("hook_name")) if registry_owner_of else "other")
            intervals[owner].append((start, end))
    return {"kuraMs": _union_ms(intervals["kura"]), "sharedHooksMs": _union_ms(intervals["shared"]),
            "otherHooksMs": _union_ms(intervals["other"])}


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _blocks(event):
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _hook_json(text):
    """The JSON object a hook printed, if any (whole stdout, else its first JSON line)."""
    if not isinstance(text, str) or not text.strip():
        return None
    candidates = [text.strip()] + [line.strip() for line in text.splitlines() if line.strip().startswith("{")]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def hook_decision(event):
    """Returns (kind, reason) for a hook_response that intervened, else None.

    kind is "deny" (PreToolUse permissionDecision deny), "block" (decision block,
    or exit code 2) or "context" (Stop additionalContext, on which Claude Code
    continues the turn).
    """
    hook_event = event.get("hook_event") or str(event.get("hook_name") or "").split(":", 1)[0]
    output = _hook_json(event.get("stdout")) or _hook_json(event.get("output")) or {}
    specific = output.get("hookSpecificOutput") if isinstance(output.get("hookSpecificOutput"), dict) else {}
    if specific.get("permissionDecision") == "deny":
        return "deny", str(specific.get("permissionDecisionReason") or output.get("reason") or "")
    if output.get("decision") == "block":
        return "block", str(output.get("reason") or "")
    if hook_event in STOP_EVENTS and isinstance(specific.get("additionalContext"), str) and specific["additionalContext"].strip():
        return "context", specific["additionalContext"]
    if event.get("exit_code") == 2 and isinstance(event.get("stderr"), str) and event["stderr"].strip():
        return "block", event["stderr"]
    return None


def parse_requirements(reason):
    """The requirement lines of a Kura message: `[id] text` under a plan header, else `N. text`."""
    lines = reason.splitlines()
    if any(header in reason for header in PLAN_HEADERS):
        start = next(i for i, line in enumerate(lines) if any(header in line for header in PLAN_HEADERS)) + 1
        requirements = []
        for line in lines[start:]:
            if not line.strip():
                break
            match = re.match(r"^\s*\[[^\]]*\]\s*(.+)$", line)
            requirements.append((match.group(1) if match else line).strip())
        return requirements
    return [match.group(1).strip() for match in (re.match(r"^\s*\d+[.)]\s+(.+)$", line) for line in lines) if match]


def _classify(tool_name, hook_event, is_plan):
    if hook_event in STOP_EVENTS:
        return "implementation_review"
    if tool_name == "ExitPlanMode":
        return "plan_review"
    if tool_name in PLAN_FILE_TOOLS and is_plan:
        return "plan_file_review"
    return "other"


def _looks_like_kura(text):
    return any(signature in text for signature in KURA_SIGNATURES) or KURA_WORD.search(text) is not None


def _plugin_name(value):
    return value.strip().split("@", 1)[0].strip().lower()


def hook_origin(event, kura_names=KURA_PLUGIN_NAMES):
    """("kura" | "other", label) when the event names its plugin or command, else None.

    A named plugin decides alone; a bare command counts as Kura only when it runs
    Kura's binary or a script from Kura's plugin directory.
    """
    for field in HOOK_PLUGIN_FIELDS:
        value = event.get(field)
        if isinstance(value, dict):
            value = value.get("name") or value.get("id")
        if isinstance(value, str) and value.strip():
            return ("kura" if _plugin_name(value) in kura_names else "other"), value.strip()
    for field in HOOK_COMMAND_FIELDS:
        value = event.get(field)
        if isinstance(value, str) and value.strip():
            return ("kura" if KURA_COMMAND.search(value) else "other"), None
    return None


def is_plan_sidecar(path):
    return isinstance(path, str) and path.endswith(PLAN_SIDECARS)


def default_plan_path(path, plans_directory=DEFAULT_PLANS_DIRECTORY):
    """A plan file in a worktree's plans directory (.try-kura/plans/) or Claude Code's default (~/.claude/plans/)."""
    if not isinstance(path, str) or is_plan_sidecar(path):
        return False
    normalized = path.replace("\\", "/")
    for directory in {DEFAULT_PLANS_DIRECTORY, LEGACY_PLANS_DIRECTORY, plans_directory}:
        directory = directory.replace("\\", "/").strip("/")
        if directory and ("/" + directory + "/" in normalized or normalized.startswith(directory + "/")):
            return True
    return re.search(r"(?:^|/)\.claude/plans/[^/]+$", normalized) is not None


def _apply_edits(base, edits):
    """base with each {old_string, new_string, replace_all} applied in order, or None if one does not apply."""
    if base is None:
        return None
    text = base
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        old, new = edit.get("old_string"), edit.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        if old == "":
            if text != "":
                return None
            text = new
            continue
        if old not in text:
            return None
        text = text.replace(old, new) if edit.get("replace_all") is True else text.replace(old, new, 1)
    return text


def _edits_of(tool_name, tool_input):
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        return edits if isinstance(edits, list) else []
    return [tool_input]


def extract_events(events, is_plan_path=default_plan_path, kura_names=KURA_PLUGIN_NAMES):
    """Plans, interventions (Kura's and other hooks') and the final result from one run's stream-json events.

    A plan version is an ExitPlanMode submission or a Write/Edit/MultiEdit of a
    file is_plan_path accepts. An ExitPlanMode whose text equals the plan file
    version just written before it is the same version, submitted.
    """
    tool_uses = {}
    unresolved = []
    plans = []
    plan_by_tool_use = {}
    file_state = {}
    pending_file_text = {}
    denied = {}
    kura, other = [], []
    origins = {}
    hook_owners = {}
    result = None
    durations = []
    plugin_names = set()

    def add_intervention(source, hook, kind, reason, hook_name, tool_use_id=None, origin_label=None):
        target_list = kura if source == "kura" else other
        tool_use = tool_uses.get(tool_use_id) or {}
        tool_input = tool_use.get("input") if isinstance(tool_use.get("input"), dict) else {}
        plan = plan_by_tool_use.get(tool_use_id)
        target = None
        if plan is not None:
            target = "Plan %d" % plan["index"]
        elif isinstance(tool_input.get("file_path"), str):
            target = os.path.basename(tool_input["file_path"]) or tool_input["file_path"]
        elif isinstance(tool_input.get("command"), str):
            target = _clip(tool_input["command"], 160)
        intervention = {
            "index": len(target_list) + 1,
            "source": source,
            "origin": origin_label,
            "hook": hook,
            "hookLabel": HOOK_LABELS[hook],
            "hookName": hook_name,
            "kind": kind,
            "reason": reason,
            "requirements": parse_requirements(reason) if source == "kura" else [],
            "planIndex": plan["index"] if plan is not None else None,
            "target": target,
        }
        target_list.append(intervention)
        return intervention

    def new_plan(text, source, path=None, partial=False):
        plan = {"index": len(plans) + 1, "text": text, "outcome": "no_response", "source": source,
                "file": os.path.basename(path) if path else None, "path": path, "partial": partial}
        plans.append(plan)
        return plan

    for event in events:
        event_type = event.get("type")
        if event_type == "assistant":
            for block in _blocks(event):
                if block.get("type") != "tool_use" or not isinstance(block.get("id"), str):
                    continue
                tool_uses[block["id"]] = block
                unresolved.append(block["id"])
                name = block.get("name")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name == "ExitPlanMode":
                    text = str(tool_input.get("plan") or "")
                    last = plans[-1] if plans else None
                    if last is not None and last["source"] in ("written", "edited") and last["outcome"] == "accepted" \
                            and not last.get("submitted") and last["text"].strip() == text.strip():
                        plan = last
                        plan["submitted"] = True
                    else:
                        plan = new_plan(text, "submitted")
                    plan_by_tool_use[block["id"]] = plan
                elif name in PLAN_FILE_TOOLS and is_plan_path(tool_input.get("file_path")):
                    path = tool_input["file_path"]
                    if name == "Write":
                        text = tool_input.get("content") if isinstance(tool_input.get("content"), str) else None
                    else:
                        text = _apply_edits(file_state.get(path), _edits_of(name, tool_input))
                    pending_file_text[block["id"]] = (path, text)
                    if text is None:
                        fragments = [edit.get("new_string") for edit in _edits_of(name, tool_input)
                                     if isinstance(edit, dict) and isinstance(edit.get("new_string"), str)]
                        plan = new_plan("\n…\n".join(fragments), "edited", path, partial=True)
                    else:
                        plan = new_plan(text, "written" if name == "Write" else "edited", path)
                    plan_by_tool_use[block["id"]] = plan
        elif event_type == "system" and event.get("subtype") == "hook_started":
            origin = hook_origin(event, kura_names)
            if origin is not None and isinstance(event.get("hook_id"), str):
                origins[event["hook_id"]] = origin
        elif event_type == "system" and event.get("subtype") == "hook_response":
            decision = hook_decision(event)
            origin = hook_origin(event, kura_names) or origins.get(event.get("hook_id"))
            if isinstance(event.get("hook_id"), str):
                # For timing: the stream names the hook's plugin, or Kura's text is in its decision. Otherwise unknown.
                if origin is not None:
                    hook_owners[event["hook_id"]] = origin[0]
                elif decision is not None and _looks_like_kura(decision[1]):
                    hook_owners[event["hook_id"]] = "kura"
            if origin is None and decision is not None:
                origin = ("kura" if _looks_like_kura(decision[1]) else "other", None)
            if decision is None:
                continue
            hook_name = str(event.get("hook_name") or "")
            hook_event = event.get("hook_event") or hook_name.split(":", 1)[0]
            tool_name = hook_name.split(":", 1)[1] if hook_event == "PreToolUse" and ":" in hook_name else None
            tool_use_id = next((tid for tid in unresolved if tool_uses[tid].get("name") == tool_name), None) if tool_name else None
            hook = _classify(tool_name, hook_event, tool_use_id in plan_by_tool_use)
            intervention = add_intervention(origin[0], hook, decision[0], decision[1], hook_name, tool_use_id, origin[1])
            if tool_use_id is not None and decision[0] in ("deny", "block"):
                denied[tool_use_id] = intervention
        elif event_type == "user":
            for block in _blocks(event):
                if block.get("type") != "tool_result":
                    continue
                tool_use_id = block.get("tool_use_id")
                if tool_use_id in unresolved:
                    unresolved.remove(tool_use_id)
                is_error = block.get("is_error") is True
                text = _text_of(block.get("content"))
                tool_name = (tool_uses.get(tool_use_id) or {}).get("name")
                if is_error and tool_use_id not in denied and tool_use_id in tool_uses:
                    # The stream lacked the hook event (no --include-hook-events);
                    # the error the model saw still carries the hook's message.
                    # A plain tool error may name Clover (a path, a file): only Kura's deny text, or a hook
                    # error naming Clover, is Kura's.
                    hook_error = HOOK_ERROR_PREFIX.match(text) is not None
                    if any(signature in text for signature in KURA_SIGNATURES) or (hook_error and KURA_WORD.search(text)):
                        source = "kura"
                    else:
                        source = "other" if hook_error else None
                    if source is not None:
                        hook = _classify(tool_name, None, tool_use_id in plan_by_tool_use)
                        denied[tool_use_id] = add_intervention(source, hook, "deny", text, "PreToolUse:%s" % tool_name, tool_use_id)
                if tool_use_id in pending_file_text:
                    path, file_text = pending_file_text.pop(tool_use_id)
                    if not is_error:
                        file_state[path] = file_text
                plan = plan_by_tool_use.get(tool_use_id)
                if plan is not None:
                    deny = denied.get(tool_use_id)
                    if deny is not None:
                        plan["outcome"] = "denied_by_kura" if deny["source"] == "kura" else "blocked_by_other"
                    else:
                        plan["outcome"] = "rejected" if is_error else "accepted"
        elif event_type == "system" and event.get("subtype") == "init" and isinstance(event.get("plugins"), list):
            # A run that waits on a background agent starts a new turn with another init.
            for plugin in event["plugins"]:
                name = plugin.get("name") if isinstance(plugin, dict) else plugin
                if isinstance(name, str) and name.strip():
                    plugin_names.add(_plugin_name(name))
        elif event_type == "result":
            # The last result is the run's final state; a run can report one per turn.
            result = event
            if isinstance(event.get("duration_ms"), (int, float)) and not isinstance(event.get("duration_ms"), bool):
                durations.append(event["duration_ms"])

    return {"plans": plans, "interventions": kura, "otherInterventions": other, "result": result, "hookOwners": hook_owners,
            "longestDurationMs": max(durations) if durations else None,
            "kuraInStream": bool(plugin_names & set(kura_names)) if plugin_names else None}


# --- diffs ----------------------------------------------------------------------

def _strip_prefix(path):
    path = path.strip()
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1]
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def parse_diff(text):
    """Files, per-file +/- counts and patches of a `git diff` (tolerates a truncated tail)."""
    files = []
    current = None
    in_hunk = False
    old_left = new_left = 0

    def finish():
        if current is not None:
            current["patch"] = "\n".join(current.pop("lines")).rstrip("\n")
            files.append(current)

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            finish()
            header = line[len("diff --git "):]
            split = header.rfind(" b/")
            old_path = _strip_prefix(header[:split]) if split > 0 else _strip_prefix(header)
            new_path = _strip_prefix(header[split + 1:]) if split > 0 else old_path
            current = {"path": new_path, "oldPath": None, "status": "modified", "additions": 0, "deletions": 0,
                       "binary": False, "lines": [], "_old": old_path}
            in_hunk = False
            continue
        if current is None:
            continue
        hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
        if hunk:
            in_hunk = True
            old_left = int(hunk.group(1)) if hunk.group(1) is not None else 1
            new_left = int(hunk.group(2)) if hunk.group(2) is not None else 1
            current["lines"].append(line)
            continue
        if in_hunk and (old_left > 0 or new_left > 0):
            current["lines"].append(line)
            if line.startswith("+"):
                current["additions"] += 1
                new_left -= 1
            elif line.startswith("-"):
                current["deletions"] += 1
                old_left -= 1
            elif line.startswith("\\"):
                pass
            else:
                old_left -= 1
                new_left -= 1
            continue
        in_hunk = False
        if line.startswith("new file mode"):
            current["status"] = "added"
        elif line.startswith("deleted file mode"):
            current["status"] = "deleted"
        elif line.startswith("rename from "):
            current["status"] = "renamed"
            current["oldPath"] = line[len("rename from "):]
        elif line.startswith("rename to "):
            current["status"] = "renamed"
            current["path"] = line[len("rename to "):]
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current["binary"] = True
            current["lines"].append(line)
        elif line.startswith("--- ") and not line.startswith("--- /dev/null"):
            current["_old"] = _strip_prefix(line[4:])
        elif line.startswith("+++ ") and not line.startswith("+++ /dev/null"):
            current["path"] = _strip_prefix(line[4:])
    finish()
    for item in files:
        old = item.pop("_old")
        if item["status"] == "deleted":
            item["path"] = old
    return {"files": files, "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files)}


def _cap_patches(diff):
    budget = MAX_PATCH_CHARS_PER_RUN
    for item in diff["files"]:
        limit = min(MAX_PATCH_CHARS_PER_FILE, max(budget, 0))
        item["truncated"] = len(item["patch"]) > limit
        if item["truncated"]:
            item["patch"] = item["patch"][:limit]
        budget -= len(item["patch"])
    return diff


# --- plans ----------------------------------------------------------------------

def plan_line_diff(original, approved):
    """Line ops from original to approved: ["eq"|"del"|"add", line] and ["skip", "<n>"] for long unchanged runs."""
    old, new = original.splitlines(), approved.splitlines()
    ops = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            run = old[i1:i2]
            if len(run) > 2 * PLAN_DIFF_CONTEXT + 1:
                ops += [["eq", line] for line in run[:PLAN_DIFF_CONTEXT]]
                ops.append(["skip", str(len(run) - 2 * PLAN_DIFF_CONTEXT)])
                ops += [["eq", line] for line in run[-PLAN_DIFF_CONTEXT:]]
            else:
                ops += [["eq", line] for line in run]
            continue
        ops += [["del", line] for line in old[i1:i2]]
        ops += [["add", line] for line in new[j1:j2]]
    return ops


# --- cost -----------------------------------------------------------------------

# Anthropic's price ratios to a model's plain input rate. Each model's input rate
# comes from its billed cost, pooled over both runs, so no price table is needed.
CACHE_WRITE_5M_RATIO = 1.25
CACHE_WRITE_1H_RATIO = 2.0
CACHE_READ_RATIO = 0.1
OUTPUT_RATIO = 5.0


def _tokens(value):
    number = _number(value)
    return max(number, 0) if number is not None else 0


def _usage_units(cost, inp, out, read, write, write_5m, write_1h):
    """A model's billed cost and its tokens in input-rate units as billed; None when the cost is unknown."""
    cost = _number(cost)
    if cost is None or cost < 0:
        return None
    if write_5m is None and write_1h is None:
        write_5m, write_1h = write, 0
    else:
        write_5m, write_1h = _tokens(write_5m), _tokens(write_1h)
        # Writes the split does not account for are priced as 5-minute writes.
        write_5m += max(write - write_5m - write_1h, 0)
    return {
        "cost": cost,
        "billedUnits": inp + CACHE_WRITE_5M_RATIO * write_5m + CACHE_WRITE_1H_RATIO * write_1h
                       + CACHE_READ_RATIO * read + OUTPUT_RATIO * out,
    }


def _model_units(result):
    """{model: units} from a result event (modelUsage, else the top-level usage); None when any cost is unknown."""
    if not isinstance(result, dict):
        return None
    model_usage = result.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        units = {}
        for model, usage in model_usage.items():
            if not isinstance(usage, dict):
                return None
            units[model] = _usage_units(
                usage.get("costUSD"), _tokens(usage.get("inputTokens")), _tokens(usage.get("outputTokens")),
                _tokens(usage.get("cacheReadInputTokens")), _tokens(usage.get("cacheCreationInputTokens")),
                usage.get("cacheCreationEphemeral5mInputTokens"), usage.get("cacheCreationEphemeral1hInputTokens"))
            if units[model] is None:
                return None
        return units
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    units = _usage_units(
        result.get("total_cost_usd"), _tokens(usage.get("input_tokens")), _tokens(usage.get("output_tokens")),
        _tokens(usage.get("cache_read_input_tokens")), _tokens(usage.get("cache_creation_input_tokens")),
        split.get("ephemeral_5m_input_tokens"), split.get("ephemeral_1h_input_tokens"))
    return {None: units} if units is not None else None


def model_input_prices(results):
    """Each model's plain input rate, from its billed cost and tokens pooled over the results.

    One rate per model for the whole report: Anthropic's real ratios do not fit
    exactly, so a rate derived per run differs between runs for the same model.
    A model in one run only is priced from that run.
    """
    pooled = {}
    for result in results:
        for model, units in (_model_units(result) or {}).items():
            cost, billed = pooled.get(model, (0.0, 0.0))
            pooled[model] = (cost + units["cost"], billed + units["billedUnits"])
    prices = {}
    for model, (cost, billed) in pooled.items():
        if billed > 0:
            prices[model] = cost / billed
        elif cost == 0:
            prices[model] = 0.0
    return prices


def borrowed_cache_tokens(events):
    """{message model: cache-read tokens the run did not write itself}, from its assistant messages; None when usage is missing.

    Walks the API calls in transcript order (one per message id, its last usage).
    A call's cache reads beyond the largest context an earlier call of the same
    model sent were cached by someone else, e.g. the other run: the first call's
    reads are all borrowed, later reads within the run's own prefix are not.
    """
    calls = {}
    for event in events or []:
        message = event.get("message") if event.get("type") == "assistant" else None
        if not isinstance(message, dict):
            continue
        key = message.get("id") if isinstance(message.get("id"), str) else object()
        calls[key] = message  # a dict keeps the first appearance's order; the last usage wins
    borrowed, largest_context = {}, {}
    for message in calls.values():
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return None
        model = message.get("model") if isinstance(message.get("model"), str) else None
        read = _tokens(usage.get("cache_read_input_tokens"))
        context = read + _tokens(usage.get("cache_creation_input_tokens")) + _tokens(usage.get("input_tokens"))
        previous = largest_context.get(model, 0)
        borrowed[model] = borrowed.get(model, 0) + max(read - previous, 0)
        largest_context[model] = max(previous, context)
    return borrowed


def cold_start_cost(result, borrowed, input_prices=None):
    """The run's billed cost as if no other run had warmed its prompt cache; None when unknown.

    Each borrowed cache-read token (borrowed_cache_tokens) is repriced from a
    cache read to a 5-minute cache write, at input_prices (model_input_prices over
    both runs), or at this run's own rates when not given. Caching within the run
    stays as billed. A message model the result does not list is priced as the
    result's only model.
    """
    units = _model_units(result)
    if units is None or borrowed is None:
        return None
    if input_prices is None:
        input_prices = model_input_prices([result])
    billed = _number(result.get("total_cost_usd"))
    total = billed if billed is not None else sum(model_units["cost"] for model_units in units.values())
    for model, tokens in borrowed.items():
        if not tokens:
            continue
        if model not in units:
            if len(units) != 1:
                return None
            model = next(iter(units))
        if model not in input_prices:
            return None
        total += tokens * input_prices[model] * (CACHE_WRITE_5M_RATIO - CACHE_READ_RATIO)
    return round(total, 6)


def token_totals(result):
    """(input tokens with cache reads and writes, output tokens) of a result event; (None, None) when unknown."""
    if not isinstance(result, dict):
        return None, None
    model_usage = result.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage and all(isinstance(usage, dict) for usage in model_usage.values()):
        usages = [(usage.get("inputTokens"), usage.get("cacheReadInputTokens"), usage.get("cacheCreationInputTokens"),
                   usage.get("outputTokens")) for usage in model_usage.values()]
    elif isinstance(result.get("usage"), dict):
        usage = result["usage"]
        usages = [(usage.get("input_tokens"), usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens"),
                   usage.get("output_tokens"))]
    else:
        return None, None
    return (sum(_tokens(inp) + _tokens(read) + _tokens(write) for inp, read, write, _ in usages),
            sum(_tokens(out) for _, _, _, out in usages))


def _plural(count, one, many):
    return "%d %s" % (count, one if count == 1 else many)


NOT_REVIEWED_PLAN = ("Kura did not review the plan: it answered \"no review needed\" (it did not take the plan "
                     "as one to review, or Kura was off).")
NOT_REVIEWED_CODE = (" It did not review the code: it answered at once, with no review task (Kura was off or "
                     "skipped it).")


def _failed_open_cause(reasons):
    """Why a review failed open, in words: the backend not answering is the case worth naming."""
    cause = "the Clover backend did not answer" if any(r in kura_log.BACKEND_DOWN for r in reasons) else "it failed open"
    return "%s (%s)" % (cause, ", ".join(reasons))


def kura_target(run_dir):
    """The Clover context item the task was picked to target (prepare --context-target), or None.

    {"item", "source", "priority", "why"}: what Kura's context holds that the code does not show, where it
    came from, and why this task touches it. Kept in the run's private state, never in either prompt.
    """
    try:
        with open(os.path.join(run_dir, ".runner", "kura-target.json"), encoding="utf-8") as target_file:
            target = json.load(target_file)
    except (OSError, ValueError):
        return None
    if not isinstance(target, dict):
        return None
    item, source = _str_or_none(target.get("item")), _str_or_none(target.get("source"))
    if not item or not source:
        return None
    return {"item": item, "source": source, "priority": _str_or_none(target.get("priority")),
            "why": _str_or_none(target.get("why"))}


def task_selection(run_dir):
    """How compete chose this task (selection.json, score_run.py select): {"tried", "others": [{"title", "summary"}]},
    or None for a task the user gave. What the runs cost or how long they took stays out of the report."""
    try:
        with open(os.path.join(run_dir, score_run.SELECTION_FILE), encoding="utf-8") as selection_file:
            selection = json.load(selection_file)
    except (OSError, ValueError):
        return None
    if not isinstance(selection, dict) or not isinstance(selection.get("runs"), list):
        return None
    tried = selection.get("chosenFrom")
    if not isinstance(tried, int) or isinstance(tried, bool) or tried < 2:
        return None
    others = []
    for run in selection["runs"]:
        if not isinstance(run, dict) or run.get("winner") is True:
            continue
        title, summary = _str_or_none(run.get("title")), _str_or_none(run.get("summary"))
        if title and summary:
            others.append({"title": title, "summary": summary.replace(score_run.TIME_LIMIT_NOTE, "")})
    return {"tried": tried, "others": others}


# --- what Kura knew (list_coding_session_requirements) ----------------------------

CONSIDERED_FILES = {"without": "kura-considered.without.json", "with": "kura-considered.with.json"}
OUTCOMES_FILE = "outcomes.json"
PRIORITY_RANK = {"info": 1, "low": 2, "medium": 3, "high": 4, "critical": 5}
CLIENT_PRIORITY = 4  # High and Critical: "none were high-risk" only below this
RISK_LABELS = {1: "Info", 2: "Low", 3: "Medium", 4: "High", 5: "Critical"}
_NAME_STOPWORDS = frozenset("a an and the of to for in on by with from its their".split())


def _load_considered(path):
    """A session result (kura_considered.py fetch, or saved by hand), or None when the file is not one.

    Only a found session with a plans or code review list counts, so "{}" or a SessionNotFound answer never reads
    as a review that raised nothing.
    """
    try:
        with open(path, encoding="utf-8") as session_file:
            session = json.load(session_file)
    except (OSError, ValueError):
        return None
    if not isinstance(session, dict) or session.get("status", "Found") != "Found":
        return None
    if not isinstance(session.get("plans"), list) and not isinstance(session.get("implementation"), list):
        return None
    return session


def _considered_session(session):
    """One session's plan review requirements (kura_considered.py fetch, or saved by hand), [] when none.

    Each: id, name, classification, priority, rank, status, requirement, explanation, threat, planIndex.
    """
    plans = session.get("plans") if isinstance(session, dict) else None
    found = []
    for index, plan in enumerate(plans if isinstance(plans, list) else []):
        requirements = plan.get("requirements") if isinstance(plan, dict) else None
        for requirement in requirements if isinstance(requirements, list) else []:
            if not isinstance(requirement, dict) or not _str_or_none(requirement.get("name")):
                continue
            priority = requirement.get("priority")
            if isinstance(priority, bool):
                priority = None
            rank = priority if isinstance(priority, int) else PRIORITY_RANK.get(str(priority or "").strip().lower())
            threats = [t for t in requirement.get("source_threats") or [] if isinstance(t, dict) and _str_or_none(t.get("title"))] \
                if isinstance(requirement.get("source_threats"), list) else []
            threat = {"title": threats[0]["title"].strip(), "level": _str_or_none(threats[0].get("threat_level")),
                      "category": _str_or_none(threats[0].get("category"))} if threats else None
            found.append({"id": _str_or_none(requirement.get("id")), "name": requirement["name"].strip(),
                          "classification": _str_or_none(requirement.get("classification")),
                          "priority": str(priority).strip() if priority is not None and str(priority).strip() else None,
                          "rank": rank, "status": _str_or_none(requirement.get("status")),
                          "requirement": _str_or_none(requirement.get("requirement")),
                          "explanation": _str_or_none(requirement.get("explanation")),
                          "threat": threat, "planIndex": index})
    return found


def _considered_implementation(session):
    """One session's code review threats with their requirements, [] when none."""
    threats = session.get("implementation") if isinstance(session, dict) else None
    found = []
    for threat in threats if isinstance(threats, list) else []:
        if not isinstance(threat, dict):
            continue
        requirements = []
        for requirement in threat.get("requirements") if isinstance(threat.get("requirements"), list) else []:
            if not isinstance(requirement, dict) or not _str_or_none(requirement.get("requirement")):
                continue
            requirements.append({"requirement": requirement["requirement"].strip(),
                                 "status": _str_or_none(requirement.get("status")),
                                 "evidence": _code_evidence(requirement.get("evidence"))})
        # What the review found already in the code: a guard that keeps the threat out (no requirement sent).
        covered = [{"requirement": candidate["requirement"].strip(), "evidence": _code_evidence(candidate.get("evidence"))}
                   for candidate in (threat.get("covered_candidates")
                                     if isinstance(threat.get("covered_candidates"), list) else [])
                   if isinstance(candidate, dict) and _str_or_none(candidate.get("requirement"))]
        severity = threat.get("severity")
        found.append({"title": _str_or_none(threat.get("title")) or "Untitled threat",
                      "severity": severity if isinstance(severity, int) and not isinstance(severity, bool) else None,
                      "category": _str_or_none(threat.get("category")), "outcome": _str_or_none(threat.get("outcome")),
                      "requirements": requirements, "covered": covered})
    return found


def _code_evidence(items):
    """Code review evidence as [{"file", "line"}]: files only, line None when the review gave none."""
    return [{"file": item["file"].strip(),
             "line": item["line"] if isinstance(item.get("line"), int) and not isinstance(item["line"], bool) else None}
            for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict) and _str_or_none(item.get("file"))]


CODE_OUTCOMES = ("fixed", "already_safe", "not_fixed")


def _load_code_outcomes(run_dir):
    """outcomes.json's codeReview: one entry per threat the Kura run's code review raised.

    [{"threat": the threat's title as Clover gave it, "title": plain words, "plain": one plain sentence,
      "outcome": "fixed" | "already_safe" | "not_fixed", "safeBecause": one plain sentence (already_safe),
      "withoutHandled": whether the run without Kura also guarded against it}]
    """
    try:
        with open(os.path.join(run_dir, OUTCOMES_FILE), encoding="utf-8") as outcomes_file:
            outcomes = json.load(outcomes_file)
    except (OSError, ValueError):
        return []
    entries = outcomes.get("codeReview") if isinstance(outcomes, dict) else None
    return [entry for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and _str_or_none(entry.get("threat"))]


def _load_plan_risk_outcomes(run_dir):
    """outcomes.json's planRisks: [{"threat": the plan threat's title as Clover gave it, "title", "plain"}]."""
    try:
        with open(os.path.join(run_dir, OUTCOMES_FILE), encoding="utf-8") as outcomes_file:
            outcomes = json.load(outcomes_file)
    except (OSError, ValueError):
        return []
    entries = outcomes.get("planRisks") if isinstance(outcomes, dict) else None
    return [entry for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and _str_or_none(entry.get("threat"))]


def _short_threat_title(title):
    """A threat title cut to its point: "Denial of service via X in SomeService" is "Denial of service via X"."""
    short = re.sub(r"\s+in\s+\[?[A-Za-z0-9_.]+\]?\s*$", "", " ".join(title.split()))
    short = short.replace("[", "").replace("]", "")
    return short[:1].upper() + short[1:]


def plan_risks(plans, items, entries):
    """The threats the Kura run's plan review found, each with the requirements it raised, highest risk first.

    A requirement belongs to a threat when its id is in the threat's requirement_ids. A threat found again in a
    later revision of the plan is one risk. Returns {"planRisks": [...], "otherItems": [names of the Kura run's
    requirements under no threat]}. title and plain come from outcomes.json; else the threat's own title, shortened.
    """
    risks = {}
    for plan in plans if isinstance(plans, list) else []:
        threats = plan.get("threats") if isinstance(plan, dict) else None
        for threat in threats if isinstance(threats, list) else []:
            if not isinstance(threat, dict) or not _str_or_none(threat.get("title")):
                continue
            title = " ".join(threat["title"].split())
            risk = risks.setdefault(title.casefold(), {"threat": title, "ids": [], "level": None, "severity": None,
                                                       "order": len(risks)})
            ids = threat.get("requirement_ids") if isinstance(threat.get("requirement_ids"), list) else []
            risk["ids"] += [i for i in ids if isinstance(i, str) and i not in risk["ids"]]
            level = _str_or_none(threat.get("threat_level"))
            rank = PRIORITY_RANK.get((level or "").lower()) or (threat.get("severity") if isinstance(threat.get("severity"), int)
                                                                and not isinstance(threat.get("severity"), bool) else None)
            if rank and (risk["severity"] is None or rank > risk["severity"]):
                risk["severity"] = rank
    found, shown = [], set()
    for risk in sorted(risks.values(), key=lambda r: (-(r["severity"] or 0), r["order"])):
        entry = next((e for e in entries if " ".join(e["threat"].split()).casefold() == risk["threat"].casefold()), {})
        names = [item["name"] for item in items if item["raisedWith"] and set(item["ids"]) & set(risk["ids"])]
        shown.update(names)
        title, plain = _str_or_none(entry.get("title")), _plain_text(entry.get("plain")) or None
        found.append({"threat": risk["threat"], "title": title or _short_threat_title(risk["threat"]), "plain": plain,
                      "risk": RISK_LABELS.get(risk["severity"]), "severity": risk["severity"], "items": names,
                      # It named requirements: none matched means the links are missing (an older fetch), not none.
                      "linked": bool(risk["ids"]),
                      "judged": bool(title and plain)})
    other = [item["name"] for item in items if item["raisedWith"] and item["name"] not in shown]
    return {"planRisks": found, "otherItems": other}


def code_caught(threats, entries):
    """What the Kura run's code review caught, one item per threat, highest risk first.

    The outcome is the agent's (outcomes.json) when it gave one; else Clover's own record: a requirement it marked
    resolved, or one sent on a threat it now calls covered, is fixed; a threat with no requirement and a guard
    already in the code is already safe; anything else is not fixed. judged says the agent gave every field.
    """
    caught = []
    for order, threat in enumerate(threats):
        # The exact title only: a near match could hand one threat another's judgment.
        entry = next((e for e in entries if " ".join(e["threat"].split()).casefold() ==
                      " ".join(threat["title"].split()).casefold()), None) or {}
        reqs, covered = threat["requirements"], threat.get("covered") or []
        if entry.get("outcome") in CODE_OUTCOMES:
            outcome = entry["outcome"]
        elif reqs and (all(r["status"] == "Resolved" for r in reqs) or (threat["outcome"] or "").casefold() == "covered"):
            outcome = "fixed"
        elif not reqs and covered:
            outcome = "already_safe"
        else:
            outcome = "not_fixed"
        sources = covered if outcome == "already_safe" else reqs
        evidence, seen = [], set()
        for item in (e for source in sources for e in source["evidence"]):
            key = (item["file"], item["line"])
            if key not in seen:
                seen.add(key)
                evidence.append(item)
        caught.append({"threat": threat["title"], "title": _str_or_none(entry.get("title")),
                       "plain": _plain_text(entry.get("plain")) or None,
                       "risk": RISK_LABELS.get(threat["severity"]), "severity": threat["severity"], "outcome": outcome,
                       "safeBecause": (_plain_text(entry.get("safeBecause")) or None) if outcome == "already_safe" else None,
                       "withoutHandled": entry.get("withoutHandled") is True, "evidence": evidence,
                       "judged": bool(_str_or_none(entry.get("title")) and _str_or_none(entry.get("plain")) and
                                      entry.get("outcome") in CODE_OUTCOMES and isinstance(entry.get("withoutHandled"), bool)
                                      and (entry["outcome"] != "already_safe" or _str_or_none(entry.get("safeBecause")))),
                       "_order": order})
    caught.sort(key=lambda item: (-(item["severity"] or 0), item["_order"]))
    for item in caught:
        del item["_order"]
    return caught


def _name_words(name):
    """The words a requirement name is matched on: lower case, stop words out, a plural s off, each cut to 5 letters."""
    words = (word for word in re.findall(r"[a-z0-9]+", name.lower()) if word not in _NAME_STOPWORDS)
    return {(word[:-1] if len(word) > 3 and word.endswith("s") else word)[:5] for word in words}


def _same_requirement(first, second):
    """Two names for one requirement: the reviews name it anew each time, so names are matched by shared words."""
    if first.strip().casefold() == second.strip().casefold():
        return True
    a, b = _name_words(first), _name_words(second)
    return bool(a and b) and len(a & b) / len(a | b) >= 0.5


def _plain_text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _evidence_point(entry):
    """One point of a side's evidence: {"plain": sentence, "file": path or None, "line": n or None}. An older
    outcomes.json gives a plain string, read as a point with no file; anything without a sentence is dropped."""
    if isinstance(entry, str):
        return {"plain": entry.strip(), "file": None, "line": None} if entry.strip() else None
    if not isinstance(entry, dict) or not isinstance(entry.get("plain"), str) or not entry["plain"].strip():
        return None
    line, path = entry.get("line"), entry.get("file")
    return {"plain": entry["plain"].strip(), "file": path.strip() or None if isinstance(path, str) else None,
            "line": line if isinstance(line, int) and not isinstance(line, bool) else None}


def _load_outcomes(run_dir):
    """outcomes.json, written by the skill's agent after the run: per requirement, handled or not in each diff.

    {"requirements": [{"requirement": name, "title": plain words, "plain": one plain sentence,
                       "without": {"handled", "plain": one plain sentence,
                                   "evidence": [{"plain": sentence, "file": path, "line": n}]}, "with": {...}}]}
    Every item the client view lists has a title and plain line; only a Must or High one left to the agent has the
    without and with judgments. requirement is the name the report shows (for a code review item, its text).
    Each field is optional (older runs): the page falls back to Kura's own text.
    """
    try:
        with open(os.path.join(run_dir, OUTCOMES_FILE), encoding="utf-8") as outcomes_file:
            outcomes = json.load(outcomes_file)
    except (OSError, ValueError):
        return {}
    entries = outcomes.get("requirements") if isinstance(outcomes, dict) else None
    found = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not _str_or_none(entry.get("requirement")):
            continue
        sides = {}
        for side in ("without", "with"):
            value = entry.get(side)
            if isinstance(value, dict) and isinstance(value.get("handled"), bool):
                evidence = value.get("evidence") if isinstance(value.get("evidence"), list) else []
                sides[side] = {"handled": value["handled"], "plain": _plain_text(value.get("plain")),
                               "evidence": [p for p in map(_evidence_point, evidence) if p]}
            else:
                sides[side] = None
        # Two entries for one text (a plan requirement and a code review item worded alike) merge: neither drops
        # the other's judgments or plain text.
        key = entry["requirement"].strip().casefold()
        earlier = found.get(key) or {"outcomes": {"without": None, "with": None}, "title": None, "plain": None}
        found[key] = {"outcomes": {side: sides[side] or earlier["outcomes"][side] for side in ("without", "with")},
                      "title": earlier["title"] or _plain_text(entry.get("title")),
                      "plain": earlier["plain"] or _plain_text(entry.get("plain"))}
    return found


def _load_risks(run_dir):
    """outcomes.json's risks: the plan review's threats in plain words, [] when absent."""
    try:
        with open(os.path.join(run_dir, OUTCOMES_FILE), encoding="utf-8") as outcomes_file:
            found = json.load(outcomes_file)
    except (OSError, ValueError):
        return []
    risks = found.get("risks") if isinstance(found, dict) else None
    return [text for text in map(_plain_text, risks) if text] if isinstance(risks, list) else []


def _item_title(item):
    return item["title"] or item["name"]


# A code review threat's outcome in the timeline's words, in this order when several are listed.
CAUGHT_WORDS = {"fixed": "fixed", "already_safe": "already safe", "not_fixed": "not fixed"}


def timeline(run, considered, risks=()):
    """What Kura did in the Kura run, in order: its plan review (risks found), each denial with what it asked for,
    the approval, then the code review. Each step: {"kind", "lead", "strong", "rest"}; the page bolds "strong"."""
    review = run.get("kuraReview") or {}
    plan, impl = review.get("plan") or {}, review.get("impl") or {}
    items = [i for i in (considered or {}).get("items") or [] if i["raisedWith"]]
    steps = []
    denials = [i for i in run.get("interventions") or [] if i.get("source") == "kura" and i.get("kind") == "deny"]
    if considered is not None and not considered.get("withLoaded", True):
        considered = None  # only the baseline's session: nothing is known of what the Kura run's review raised
    if considered is None and not risks:
        # What the review raised was not fetched: say it read the plan, never that it found nothing.
        if plan.get("verdicts"):
            steps.append({"kind": "read", "lead": "Kura read the agent\u2019s plan.", "strong": "", "rest": ""})
    elif plan.get("verdicts") or items or risks:
        # The risks by name only as the agent put them in plain words (outcomes.json "risks"); never the fixes'
        # titles, which the denial step names.
        # Threats, never requirements (one threat can raise several): the plain risks, else the fetched plan threats.
        count = len(risks) or (considered or {}).get("planThreats") or 0
        found = "%d %s" % (count, "risk" if count == 1 else "risks") if count else \
            ("no risks" if considered is not None and not items and not denials and not plan.get("denied") else None)
        steps.append({"kind": "read", "lead": "Kura read the agent\u2019s plan" + (" and found " + found if found else ""),
                      "strong": "", "rest": (": " + "; ".join(risks) if risks else "") + "."})
    for denial in denials or [{}] * int(plan.get("denied") or 0):
        reason = str(denial.get("reason") or "").casefold()
        # What the denial asked for: the items whose name or requirement text it quotes.
        asked = [_item_title(i) for i in items
                 if reason and any(t.casefold() in reason for t in [i["name"]] + i["requirementTexts"])]
        steps.append({"kind": "deny", "lead": "Kura ", "strong": "blocked the plan",
                      "rest": (" and asked for: " + "; ".join(asked) if asked else "") + "."})
    if plan.get("lastApproved") is True:
        steps.append({"kind": "approve", "lead": "The agent fixed the plan. " if steps and steps[-1]["kind"] == "deny" else "",
                      "strong": "Kura approved it." if steps and steps[-1]["kind"] == "deny" else "Kura approved the plan.",
                      "rest": ""})
    elif plan.get("lastApproved") is False:
        steps.append({"kind": "deny", "lead": "", "strong": "Kura did not approve the last plan.", "rest": ""})
    unfinished = impl.get("accepted", 0) > impl.get("completed", 0)
    if unfinished and not impl.get("completed"):
        steps.append({"kind": "code", "lead": "Kura\u2019s check of the final code did not finish.", "strong": "",
                      "rest": ""})
    elif impl.get("completed"):
        resolved = sum(1 for r in (considered or {}).get("codeReview") or [] if r["status"] == "Resolved")
        asked = int(impl.get("requirements") or 0)
        # Only when every check finished is the last one known to cover the final code.
        text = "Kura checked the code" if unfinished else "Kura checked the final code"
        # The threats its review raised, with their outcomes: the same list the top tile counts and the cards show.
        caught = (considered or {}).get("codeCaught") or []
        if caught:
            outcomes = [CAUGHT_WORDS.get(c.get("outcome"), CAUGHT_WORDS["not_fixed"]) for c in caught]
            counts = [(word, outcomes.count(word)) for word in CAUGHT_WORDS.values() if word in outcomes]
            text += " for %d %s: %s." % (len(caught), "threat" if len(caught) == 1 else "threats",
                                         counts[0][0] if len(counts) == 1 else
                                         ", ".join("%d %s" % (n, word) for word, n in counts))
        else:
            text += "."
            if resolved:
                text += " It confirmed %d %s." % (resolved, "fix" if resolved == 1 else "fixes")
        # Requirements the code reviews raised over the whole run (each review counts its own).
        text += " It asked for %d more %s in all." % (asked, "fix" if asked == 1 else "fixes") if asked else \
            (" It found nothing new." if not resolved and not caught else "")
        # Totals cannot tell which check a later one replaced: say some did not finish, not that the last one did not.
        if unfinished:
            text += " Some of its checks did not finish."
        steps.append({"kind": "code", "lead": text, "strong": "", "rest": ""})
    return steps


def kura_review_clean(run):
    """Kura's log shows a finished, clean review of the Kura run: its plan approved without a denial ("approved"; a
    logged denial makes it approved_after_denial or denied), no review failed open, and no code review left pending.
    Only then may the page say Kura found nothing high-risk."""
    if (run.get("planVerdict") or {}).get("status") != "approved":
        return False
    review = run.get("kuraReview")
    if not review:
        return True
    impl = review["impl"]
    # Code review requirements in the log, beyond what the saved result shows, are findings too.
    return not kura_log.failed_reviews(review) and impl.get("accepted", 0) <= impl.get("completed", 0) and \
        not impl.get("requirements", 0)


def considered_skip_reason(run_dir):
    """The short reason the last fetch of Kura's review details failed, or None (fetched, or never tried)."""
    try:
        with open(os.path.join(run_dir, "kura-considered.skipped.json"), encoding="utf-8") as handle:
            reason = json.load(handle).get("reason")
    except (OSError, ValueError, AttributeError):
        return None
    return reason.strip()[:200] if isinstance(reason, str) and reason.strip() else None


def kura_considered(run_dir, session_ids=None, kura_reviewed=False, baseline_cut=False):
    """The "What Kura knew" section: every requirement Clover's reviews raised in either run's session.

    None when neither run has a session file (the fetch was skipped), so the page leaves the section out; a fetched
    session with no requirement keeps the section, which then says Kura raised nothing.
    The baseline's session was reviewed too, with intervention off: Kura's verdicts were recorded, not shown.
    baseline_cut: the baseline hit its time limit, so what its code lacks may only be unfinished, never a miss
    (its "without" outcome is then handled None, unless it did it).
    """
    loaded = {side: _load_considered(os.path.join(run_dir, name)) for side, name in CONSIDERED_FILES.items()}
    for side, session in loaded.items():
        # Rows saved for another session (a side rerun after they were fetched) are not this run's.
        expected = (session_ids or {}).get(side)
        if session and expected and _str_or_none(session.get("agent_session_id")) not in (None, expected):
            loaded[side] = None
    sessions = {side: _considered_session(session) for side, session in loaded.items()}
    implementation = {side: _considered_implementation(session) for side, session in loaded.items()}
    if not any(session is not None for session in loaded.values()):
        return None
    # "Nothing to raise" needs the Kura run's own result: an empty baseline alone says nothing about it.
    if loaded["with"] is None and not any(sessions.values()) and not any(implementation.values()):
        return None
    rows = []
    for side in ("without", "with"):
        for requirement in sessions[side]:
            row = next((r for r in rows if any(_same_requirement(requirement["name"], name) for name in r["names"])), None)
            if row is None:
                row = {"name": requirement["name"], "names": [], "without": [], "with": []}
                rows.append(row)
            if requirement["name"] not in row["names"]:
                row["names"].append(requirement["name"])
            row[side].append(requirement)
    outcomes = _load_outcomes(run_dir)
    items = []
    for row in rows:
        cells = row["without"] + row["with"]
        lead = sorted(cells, key=lambda c: (c["classification"] != "Must", -(c["rank"] or 0)))[0]
        required = any(c["classification"] == "Must" for c in cells)
        level = lead["rank"] or PRIORITY_RANK.get(str((lead["threat"] or {}).get("level") or "").strip().lower()) or 0
        # outcomes.json names an item by its name or its requirement text (SKILL.md): either matches.
        keys = [n.casefold() for n in row["names"]] + [c["requirement"].casefold() for c in cells if c["requirement"]]
        found = next((outcomes[k] for k in keys if k in outcomes), None)
        sides = dict(found["outcomes"]) if found else {"without": None, "with": None}
        if baseline_cut and (sides["without"] or {}).get("handled") is not True:
            sides["without"] = {"handled": None, "plain": None, "evidence": []}
        done = {side: (sides[side] or {}).get("handled") for side in ("without", "with")}
        # changed: Kura raised it in the Kura run, and only that run did it. bonus: only the baseline's (watch-only)
        # review raised it, and only the Kura run did it. notDone: neither run did it.
        if done["with"] is True and done["without"] is False:
            group = "changed" if row["with"] else "bonus"
        elif done["with"] is False and done["without"] is False:
            group = "notDone"
        elif done["with"] is False and done["without"] is True:
            group = "baselineOnly"  # done only without Kura: shown too, so the comparison is fair both ways
        else:
            group = "other"
        items.append({"name": row["name"], "type": "Required" if required else "Suggested",
                      "risk": RISK_LABELS.get(level),
                      "requirement": lead["requirement"] or next((c["requirement"] for c in cells if c["requirement"]), None),
                      "explanation": lead["explanation"] or next((c["explanation"] for c in cells if c["explanation"]), None),
                      "threat": lead["threat"] or next((c["threat"] for c in cells if c["threat"]), None),
                      "requirementTexts": [c["requirement"] for c in cells if c["requirement"]],
                      "raisedWith": bool(row["with"]), "raisedWithout": bool(row["without"]),
                      # The Kura run's requirement ids: its plan threats name them (planRisks groups by them).
                      "ids": [c["id"] for c in row["with"] if c.get("id")],
                      # Whether the Kura run's own review required it (type also counts the baseline's watch-only one).
                      "requiredWith": any(c["classification"] == "Must" for c in row["with"]),
                      "title": found["title"] if found else None, "plain": found["plain"] if found else None,
                      "outcomes": sides, "group": group,
                      # Both diffs are judged only for a Required or High/Critical item; a suggestion gets a plain
                      # title and line only.
                      "needsJudgment": required or level >= CLIENT_PRIORITY,
                      "_order": (not required, -level, row["name"].casefold())})
    # Required first, then by risk (Critical, High, Medium, Low), then by name.
    items.sort(key=lambda item: item["_order"])
    for item in items:
        del item["_order"]
    # What the Kura run's code review checked: requirements it resolved or tied to code. The baseline's code
    # review was recorded with intervention off, so it is never shown as Kura's work.
    # Each takes the plain title and line outcomes.json gives its requirement text (no judgment of the diffs).
    code_review = [{"requirement": r["requirement"], "status": r["status"], "threat": threat["title"],
                    "evidence": r["evidence"]}
                   for threat in implementation["with"] for r in threat["requirements"]
                   if r["status"] == "Resolved" or r["evidence"]]
    # "Kura found N items": what the Kura run's own reviews raised (the baseline's watch-only review is not the Kura
    # run's), distinct requirements of its plan and code reviews. A code review threat with no requirement text
    # counts once by its title.
    code_review_names = {r["requirement"].casefold() for threat in implementation["with"]
                         for r in threat["requirements"] if r["requirement"]}
    code_review_names |= {"threat:" + threat["title"].casefold() for threat in implementation["with"]
                          if not threat["requirements"]}
    # A code review item that repeats a plan requirement's text counts once.
    code_review_names -= {c["requirement"].casefold() for row in rows for c in row["with"] if c["requirement"]}
    checked = sum(1 for row in rows if row["with"]) + len(code_review_names)
    # "none were high-risk" only when every counted item's risk is known and below High: a High/Critical code review
    # threat or an item of unknown priority rules it out.
    may_be_high_risk = any(threat["severity"] is None or threat["severity"] >= CLIENT_PRIORITY
                           for threat in implementation["with"]) or \
        any(requirement["rank"] is None for requirement in sessions["with"])
    with_plans = (loaded["with"] or {}).get("plans") if isinstance(loaded["with"], dict) else None
    plan_threats = sum(len([t for t in plan.get("threats") or [] if isinstance(t, dict)])
                       for plan in with_plans or [] if isinstance(plan, dict) and isinstance(plan.get("threats"), list))
    result = {"items": items, "codeReview": code_review, "checked": checked, "mayBeHighRisk": may_be_high_risk,
            # The "Kura found …" line speaks for the Kura run: only with its own result and a plan review.
            "kuraReviewed": bool(kura_reviewed and loaded["with"] is not None),
            # The Kura run's own session was loaded: only then can "no risks" be said of it.
            "withLoaded": loaded["with"] is not None,
            # The Kura run's code review: threats it raised (none: it found nothing new).
            "codeThreats": len(implementation["with"]),
            # What the Kura run's code review caught, per threat (the report's own section).
            "codeCaught": code_caught(implementation["with"], _load_code_outcomes(run_dir)),
            # The threats the Kura run's plan review evaluated (0 also when the fetch predates them).
            "planThreats": plan_threats,
            # Each of them with the requirements it raised, for "1 · Plan review"; and the Kura run's requirements
            # under none of them ("Other requirements").
            **plan_risks(with_plans, items, _load_plan_risk_outcomes(run_dir)),
            # Items still waiting for the agent's judgment of both diffs.
            "pending": sum(1 for item in items if item["needsJudgment"] and
                           None in (item["outcomes"]["without"], item["outcomes"]["with"]))}
    result["pending"] += sum(1 for item in result["codeCaught"] if not item["judged"])
    result["pending"] += sum(1 for risk in result["planRisks"] if not risk["judged"])
    return result


def outcome_summary(kura_run):
    """The one-line security outcome of the run with Kura, for the top of the page.

    A hook that fails open prints nothing, like one that approves, so "reviewed"
    is said only when Kura's log (kuraReview) shows a verdict.
    """
    if kura_run["kuraLoaded"] is False:
        return "Kura was not loaded in the run with Kura, so it did not review anything."
    interventions = kura_run["interventions"]
    review = kura_run.get("kuraReview")
    plan = review["plan"] if review else None
    if interventions:
        requirements = sum(len(item["requirements"]) for item in interventions)
        summary = "Kura stepped in %s and raised %s." % (_plural(len(interventions), "time", "times"),
                                                         _plural(requirements, "requirement", "requirements"))
    elif review is None:
        summary = "Kura did not step in. Its log was not captured, so its plan review is unconfirmed."
    elif plan["failOpen"]:
        # Before any verdict: a version Kura could not review went on unreviewed, so this is never an approval.
        summary = "Kura could not review the plan: %s, so the run went on unreviewed." % \
            _failed_open_cause(plan["failOpen"])
    elif plan["verdicts"] and plan.get("denied"):
        summary = "Kura's log shows it denied the plan %s, though the run's output does not show the denial." % \
            _plural(plan["denied"], "time", "times")
    elif plan["verdicts"]:
        summary = "Kura reviewed the plan and found nothing to add."
    elif plan["notReviewed"]:
        summary = NOT_REVIEWED_PLAN
    else:
        summary = "Kura did not step in, and its log shows no review of the plan."
    if interventions and plan and plan["failOpen"]:
        summary += " It could not review every version of the plan: %s." % _failed_open_cause(plan["failOpen"])
    return summary + _code_review_summary(review["impl"] if review else None)


def _code_review_summary(impl):
    """The implementation (code) review, when Kura's log shows any of it; "" otherwise."""
    if not impl:
        return ""
    if impl["failOpen"]:
        return " It could not review the code: %s." % _failed_open_cause(impl["failOpen"])
    if impl["featureOff"]:
        return " Its code review is off for your organization."
    if impl["completed"] and not impl.get("accepted", 1):
        # Completed with no task (kura_log's review counting): the "enforcement off" reply, not a review.
        return NOT_REVIEWED_CODE
    if impl["completed"]:
        if not impl["requirements"]:
            return " It reviewed the code and found nothing to add."
        return " It reviewed the code and raised %s." % _plural(impl["requirements"], "requirement", "requirements")
    if impl["submitted"]:
        return " Its code review had not finished when the run ended."
    if impl["skipped"]:
        return " It did not review the code (%s)." % ", ".join(impl["skipped"])
    return ""


# --- runs -----------------------------------------------------------------------

def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _read_text(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as text_file:
        return text_file.read()


def _clip(text, limit=STATUS_DETAIL_LIMIT):
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _variants(path):
    """path as given, absolute and symlink-resolved (macOS /var vs /private/var), with / separators."""
    found = []
    for candidate in (path, os.path.abspath(path), os.path.realpath(path)):
        candidate = candidate.replace("\\", "/").rstrip("/")
        if candidate.startswith("/private/"):
            found.append(candidate[len("/private"):])
        elif candidate.startswith(("/var/", "/tmp/")):
            found.append("/private" + candidate)
        found.append(candidate)
    return set(found)


def _plan_file_list(meta_run):
    files = meta_run.get("planFiles")
    if not isinstance(files, list):
        return []
    return [item.replace("\\", "/").lstrip("/") for item in files if isinstance(item, str) and item.strip()]


def plan_path_matcher(run_dir, name, plan_files, plans_directory=DEFAULT_PLANS_DIRECTORY):
    """Accepts a path in a worktree plans directory, this run's copied plans, a listed plan file, or ~/.claude/plans/."""
    plans_dirs = _variants(os.path.join(run_dir, "plans", name))
    moved_dir = re.compile(r"/(?:try-kura|kura-try)/[^/]+/plans/%s/[^/]+$" % re.escape(name))

    def is_plan_path(path):
        if not isinstance(path, str) or not path.strip() or is_plan_sidecar(path):
            return False
        if default_plan_path(path, plans_directory):
            return True
        normalized = path.replace("\\", "/")
        if any(normalized.startswith(directory + "/") for directory in plans_dirs):
            return True
        if any(normalized.endswith("/" + item) for item in plan_files):
            return True
        return moved_dir.search(normalized) is not None

    return is_plan_path


def _read_inside(root, relative):
    """Content of root/relative when it is a file inside root (symlinks resolved), else None."""
    path = os.path.realpath(os.path.join(root, relative))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as text_file:
        return text_file.read(MAX_PLAN_FILE_CHARS)


def read_plan_files(run_dir, plan_files):
    """{relative path: content} of the listed plan files that sit inside the run dir (sidecars skipped)."""
    root = os.path.realpath(run_dir)
    contents = {}
    for item in plan_files:
        content = None if is_plan_sidecar(item) else _read_inside(root, item)
        if content is not None:
            contents[item] = content
    return contents


def read_requirements_sidecar(run_dir, name):
    """The .clover-requirements.md file Kura left next to this run's plan, if the runner copied one."""
    root = os.path.realpath(run_dir)
    directory = os.path.join(root, "plans", name)
    if not os.path.isdir(directory):
        return None
    for entry in sorted(os.listdir(directory)):
        if entry.endswith(REQUIREMENTS_SIDECAR):
            content = _read_inside(root, os.path.join("plans", name, entry))
            if content is not None and content.strip():
                return {"file": entry, "text": content, "requirements": parse_requirements(content)}
    return None


def _final_file_for(path, final_files):
    if not path:
        return None
    normalized = path.replace("\\", "/")
    for item, content in final_files.items():
        if normalized.endswith("/" + item) or os.path.basename(normalized) == os.path.basename(item):
            return content
    return None


def settle_plans(plans, final_files):
    """Fills unknown plan text from the final plan files, and adds the files when the stream showed no plan."""
    last_by_path = {}
    for plan in plans:
        if plan["path"]:
            last_by_path[plan["path"]] = plan
    for path, plan in last_by_path.items():
        content = _final_file_for(path, final_files)
        if plan["partial"] and plan["outcome"] == "accepted" and content is not None:
            plan["text"], plan["partial"], plan["fromFinalFile"] = content, False, True
    if not plans:
        for item, content in sorted(final_files.items()):
            plans.append({"index": len(plans) + 1, "text": content, "outcome": "final_file", "source": "file",
                          "file": os.path.basename(item), "path": None, "partial": False, "fromFinalFile": True})
    for plan in plans:
        plan.pop("path", None)
    return plans


def seed_text(run_dir, meta_run):
    """The plan the run was seeded with (meta seededFrom, a file inside the run dir), or None."""
    source = meta_run.get("seededFrom")
    if not isinstance(source, str) or not source.strip():
        return None
    source = source.replace("\\", "/").lstrip("/")
    return None if is_plan_sidecar(source) else _read_inside(os.path.realpath(run_dir), source)


def _same_plan(a, b):
    return a is not None and b is not None and [line.rstrip() for line in a.strip().splitlines()] == \
        [line.rstrip() for line in b.strip().splitlines()]


def baseline_plan(run, seed):
    """The baseline's ORIGINAL plan (its first whole version), as the report shows it, and how it relates to the seed.

    sentToKura: the Kura run was seeded with exactly this plan. seededWith: else, the baseline version the seed
    matches (run dirs from before seeding took the original, which seeded with the final plan file).
    """
    plans = run["plans"]
    if not plans:
        return None
    first = next((plan for plan in plans if plan["outcome"] in ("accepted", "final_file") and not plan["partial"]),
                 plans[0])
    sent = _same_plan(seed, first["text"])
    seeded_with = None
    if seed is not None and not sent:
        seeded_with = next((plan["index"] for plan in reversed(plans) if _same_plan(seed, plan["text"])), None)
    return {"index": first["index"], "text": first["text"], "partial": first["partial"], "file": first.get("file"),
            # Only the final plan file was recorded (the transcript shows no version): it may not be the original.
            "fromFinalFile": first["outcome"] == "final_file",
            "revisions": sum(1 for plan in plans if plan["index"] > first["index"]),
            "seeded": seed is not None, "sentToKura": sent, "seededWith": seeded_with}


def seed_comparison(run_dir, meta_run, plans, approved):
    """What the Kura run changed in the baseline's plan it started from (meta seededFrom), or None when it wrote its own.

    available is False when the baseline plan file or an accepted, complete final plan is missing.
    """
    source = meta_run.get("seededFrom")
    if not isinstance(source, str) or not source.strip():
        return None
    source = source.replace("\\", "/").lstrip("/")
    baseline = None if is_plan_sidecar(source) else _read_inside(os.path.realpath(run_dir), source)
    final = plans[approved - 1] if approved is not None else None
    seed = {"file": os.path.basename(source), "available": False, "unchanged": False, "diff": None}
    if baseline is None or final is None or final["partial"]:
        return seed
    seed["available"] = True
    if baseline.splitlines() == final["text"].splitlines():
        seed["unchanged"] = True
    else:
        seed["diff"] = plan_line_diff(baseline, final["text"])
    return seed


def build_run(run_dir, name, meta_run, plan_only, kura_names=KURA_PLUGIN_NAMES, plans_directory=DEFAULT_PLANS_DIRECTORY,
              hook_sources=None, interactive=False):
    events, unreadable, lines = read_stream(os.path.join(run_dir, name + ".jsonl"))
    user_messages = []
    if interactive and events is not None:
        events, user_messages = interactive_events(events)
        lines = list(range(len(events)))
    plan_files = _plan_file_list(meta_run)
    extracted = extract_events(events or [], plan_path_matcher(run_dir, name, plan_files, plans_directory), kura_names)
    result = extracted["result"]
    exit_code = meta_run.get("exitCode")

    if events is None:
        status, detail = "missing", "No output stream was recorded for this run."
    elif meta_run.get("timedOut") is True:
        status, detail = "timed_out", "The run hit its time limit; this shows what it did before it was stopped."
    elif result is None:
        status = "crashed"
        detail = "The run ended without a final result"
        detail += " (exit code %s)." % exit_code if exit_code is not None else "."
    elif result.get("is_error") is True:
        status = "error"
        detail = "The run finished with an error: " + _clip(str(result.get("result") or "no message"))
    elif isinstance(exit_code, int) and exit_code != 0:
        status, detail = "error", "The run exited with code %d." % exit_code
    else:
        status, detail = "completed", None

    duration = extracted["longestDurationMs"]
    if duration is None:
        started, ended = _parse_time(meta_run.get("startedAt")), _parse_time(meta_run.get("endedAt"))
        if started is not None and ended is not None and ended >= started:
            duration = int((ended - started).total_seconds() * 1000)

    kura_loaded = meta_run.get("kuraLoaded") if isinstance(meta_run.get("kuraLoaded"), bool) else extracted["kuraInStream"]
    registry_owner_of = None
    if hook_sources is not None:
        def registry_owner_of(hook_name):
            return registry_owner(hook_name, hook_sources, kura_loaded is not False)
    # An interactive session's lines were never timed as they arrived: its hook wait is unknown, never zero.
    timing = None if interactive else read_timing(os.path.join(run_dir, name + ".timing.tsv"))
    waits = hook_wait(events or [], lines, timing, extracted["hookOwners"], registry_owner_of)
    input_tokens, output_tokens = token_totals(result)

    plans = settle_plans(extracted["plans"], read_plan_files(run_dir, plan_files))
    accepted = [plan["index"] for plan in plans if plan["outcome"] in ("accepted", "final_file")]
    original = plans[0]["index"] if plans else None
    approved = accepted[-1] if accepted else None
    # What Kura changed: only in the run with Kura, and only from the first plan version Kura pushed back on
    # (a denial or requirements) to the approved plan. Not from the seed or the first version: the agent's own
    # edits before that review are not Kura's, and Kura judged exactly that version.
    # A seeded run diffs against the plan it was given (the baseline's original, which it was told to write
    # unchanged and Kura reviewed); a run that wrote its own plan, against the version Kura pushed back on.
    kura_plan_items = [item for item in extracted["interventions"] if item["planIndex"] is not None]
    reviewed = kura_plan_items[0]["planIndex"] if name == "with" and kura_plan_items else None
    seed = seed_text(run_dir, meta_run)
    plan_diff, diff_from = None, None
    if reviewed is not None and approved is not None and approved > reviewed:
        if seed is not None:
            diff_from = {"label": "Original (the baseline's plan)", "text": seed}
        else:
            diff_from = {"label": "Reviewed by Kura (plan %d)" % reviewed, "text": plans[reviewed - 1]["text"]}
        if _same_plan(diff_from["text"], plans[approved - 1]["text"]):
            diff_from = None
        else:
            plan_diff = plan_line_diff(diff_from["text"], plans[approved - 1]["text"])
    kura_review = read_kura_review(run_dir, name)
    seeded = isinstance(meta_run.get("seededFrom"), str) and bool(meta_run["seededFrom"].strip())

    diff = None
    if not plan_only:
        diff_text = _read_text(os.path.join(run_dir, name + ".diff"))
        if diff_text is None:
            diff = {"available": False, "files": [], "additions": 0, "deletions": 0}
        else:
            diff = _cap_patches(parse_diff(diff_text))
            diff["available"] = True

    return {
        "name": name,
        "label": RUN_LABELS[name],
        "status": status,
        "statusDetail": detail,
        "branch": meta_run.get("branch") if isinstance(meta_run.get("branch"), str) else None,
        "kuraLoaded": kura_loaded,
        "stats": {
            "durationMs": duration,
            "turns": _number((result or {}).get("num_turns")),
            "costUsd": _number((result or {}).get("total_cost_usd")),
            "costColdStartUsd": None,  # set by build_data at a rate shared by both runs
            "isError": (result or {}).get("is_error") is True,
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            # From the runner's timing file; None for older runs without one.
            "kuraWaitMs": waits["kuraMs"] if waits else None,
            "sharedHooksWaitMs": waits["sharedHooksMs"] if waits else None,
            "otherHooksWaitMs": waits["otherHooksMs"] if waits else None,
            "agentMs": max(duration - waits["kuraMs"], 0) if waits and duration is not None else None,
        },
        "plans": plans,
        "originalPlan": original,
        "approvedPlan": approved,
        # The version "What Kura changed" starts from; None when Kura never pushed back on the plan.
        "reviewedPlan": reviewed if plan_diff is not None else None,
        "planDiff": plan_diff,
        # The plan "What Kura changed" starts from: {label, text}; None without a diff.
        "planDiffFrom": diff_from,
        # How many times the agent rewrote or edited its plan after the first version, whoever asked.
        "planRevisions": max(len(plans) - 1, 0),
        # Kura's plan verdict, said in one line (run with Kura only).
        "planVerdict": plan_verdict(kura_loaded, kura_review, kura_plan_items, seeded) if name == "with" else None,
        "seed": seed_comparison(run_dir, meta_run, plans, approved),
        "interventions": extracted["interventions"],
        "requirementsFile": read_requirements_sidecar(run_dir, name),
        "diff": diff,
        "unreadableLines": unreadable,
        "result": result,
        "borrowedCacheTokens": borrowed_cache_tokens(events) if events is not None else None,
        # What Kura's own log says it did (<name>.kura.log, which finish copies); None without one.
        "kuraReview": kura_review,
        # Interactive runs: what the person typed after the task prompt, in order.
        "userMessages": user_messages,
    }


def plan_verdict(kura_loaded, review, plan_items, seeded):
    """What Kura did with the plan, in one line, from its own log (a fail-open prints nothing, like an approval).

    {"status": approved | approved_after_denial | denied | failed_open | not_reviewed | no_review | unconfirmed |
    not_loaded, "text", "requirements": what its plan interventions asked for}.
    """
    requirements = []
    for item in plan_items:
        for requirement in item["requirements"]:
            if requirement not in requirements:
                requirements.append(requirement)

    def verdict(status, text):
        return {"status": status, "text": text, "requirements": requirements}

    if kura_loaded is False:
        return verdict("not_loaded", "Kura was not loaded in this run, so it did not review the plan.")
    if review is None:
        denials = sum(1 for item in plan_items if item["kind"] in ("deny", "block"))
        if denials:
            return verdict("unconfirmed", "Kura denied the plan %d× (the run's output shows it); its log was not "
                                          "captured, so its final verdict is unconfirmed." % denials)
        return verdict("unconfirmed", "Kura's log was not captured, so its plan review is unconfirmed.")
    plan = review["plan"]
    if plan["failOpen"]:
        # Before any verdict: a version Kura could not review went on unreviewed, so this is never an approval.
        text = "Kura could not review the plan: %s, so the plan went on unreviewed." % _failed_open_cause(plan["failOpen"])
        if plan["verdicts"]:
            text = "Kura could not review every version of the plan: %s." % _failed_open_cause(plan["failOpen"])
            if plan.get("denied"):
                text += " Its other reviews denied it %d× (up to %s)." % (
                    plan["denied"], _plural(plan["mustMax"], "Must requirement", "Must requirements"))
        return verdict("failed_open", text)
    if plan["verdicts"]:
        text = "Kura reviewed the plan%s: " % (" (seeded from the baseline)" if seeded else "")
        if plan.get("denied"):
            text += "denied it %d× (up to %s)" % (plan["denied"], _plural(plan["mustMax"], "Must requirement",
                                                                           "Must requirements"))
            if plan.get("lastApproved"):
                status, text = "approved_after_denial", text + ", then approved the revision."
            else:
                status, text = "denied", text + ", and approved no version of it."
        else:
            must = plan.get("lastMust") if plan.get("lastMust") is not None else plan["mustMax"]
            status, text = "approved", text + "approved, %s." % _plural(must, "Must requirement", "Must requirements")
        return verdict(status, text)
    if plan["notReviewed"]:
        return verdict("not_reviewed", NOT_REVIEWED_PLAN)
    return verdict("no_review", "Kura's log shows no review of the plan.")


def _log_reviews(review):
    """How many reviews Kura's log shows: plans it took for review (a verdict, or "review needed"), and
    code reviews it ran as a task. With enforcement off the backend answers at once ("no review needed",
    a code review completed with no task), and a submit is logged before auth and the request: no review."""
    if not review:
        return 0
    plan = review["plan"]
    return max(plan["verdicts"], plan.get("reviewNeeded", 0)) + review["impl"].get("accepted", 0)


def _has_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as log_file:
            return any(line.strip() for line in log_file)
    except OSError:
        return False


def read_kura_review(run_dir, name):
    path = os.path.join(run_dir, name + ".kura.log")
    try:
        with open(path, encoding="utf-8", errors="replace") as log_file:
            return kura_log.evidence(log_file.readlines())
    except OSError:
        return None


def _str_or_none(value):
    return value if isinstance(value, str) and value else None


def _normalize_mode(value):
    return "plan-only" if isinstance(value, str) and value.lower().replace("_", "-") in ("plan-only", "plan") else "implement"


def _normalize_strategy(value):
    normalized = value.strip().lower().replace("_", "-") if isinstance(value, str) else ""
    return "clover-toggle" if normalized in ("clover-toggle", "toggle") else "per-run-settings"


def kura_plugin_names(meta):
    """Kura's plugin names, plus the one meta.kuraPluginId names."""
    names = set(KURA_PLUGIN_NAMES)
    if isinstance(meta.get("kuraPluginId"), str) and meta["kuraPluginId"].strip():
        names.add(_plugin_name(meta["kuraPluginId"]))
    return tuple(sorted(names))


def load_meta(run_dir):
    path = os.path.join(run_dir, "meta.json")
    if not os.path.isfile(path):
        raise ReportError("meta.json not found in %s — is this a try-kura run directory?" % run_dir)
    try:
        with open(path, encoding="utf-8") as meta_file:
            meta = json.load(meta_file)
    except ValueError as error:
        raise ReportError("meta.json in %s is not valid JSON: %s" % (run_dir, error))
    if not isinstance(meta, dict):
        raise ReportError("meta.json in %s is not a JSON object" % run_dir)
    return meta


def build_data(run_dir):
    meta = load_meta(run_dir)
    task = meta.get("task") if isinstance(meta.get("task"), dict) else {}
    repo = meta.get("repo") if isinstance(meta.get("repo"), dict) else {}
    runs_meta = meta.get("runs") if isinstance(meta.get("runs"), dict) else {}
    mode = _normalize_mode(meta.get("mode"))
    strategy = _normalize_strategy(meta.get("strategy"))
    base_commit = _str_or_none(repo.get("baseCommit"))
    kura_names = kura_plugin_names(meta)
    hook_sources = load_hook_sources(meta)
    plans_directory = meta["plansDirectory"] if isinstance(meta.get("plansDirectory"), str) and meta["plansDirectory"].strip() \
        else DEFAULT_PLANS_DIRECTORY

    # Interactive (the default since run-pair.sh's --headless): each run was a session the person drove.
    interactive = meta.get("interactive") is True
    runs = {}
    for name in RUN_NAMES:
        meta_run = runs_meta.get(name) if isinstance(runs_meta.get(name), dict) else {}
        runs[name] = build_run(run_dir, name, meta_run, mode == "plan-only", kura_names, plans_directory, hook_sources,
                               interactive)
    results = {name: run.pop("result") for name, run in runs.items()}
    borrowed = {name: run.pop("borrowedCacheTokens") for name, run in runs.items()}
    input_prices = model_input_prices(results.values())
    for name, run in runs.items():
        run["stats"]["costColdStartUsd"] = cold_start_cost(results[name], borrowed[name], input_prices)
    with_meta = runs_meta.get("with") if isinstance(runs_meta.get("with"), dict) else {}
    runs["without"]["baselinePlan"] = baseline_plan(runs["without"], seed_text(run_dir, with_meta))
    runs["with"]["baselinePlan"] = None
    baseline = runs["without"]
    baseline_log_reviews = _log_reviews(baseline.get("kuraReview"))
    # clover-toggle: Kura stays loaded and logs every session it starts, so a baseline without log lines
    # cannot show enforcement was off (a hook that approves prints nothing). None: no log is expected.
    baseline_log_captured = _has_lines(os.path.join(run_dir, "without.kura.log")) if strategy == "clover-toggle" else None

    started = [_parse_time((runs_meta.get(name) or {}).get("startedAt")) for name in RUN_NAMES if isinstance(runs_meta.get(name), dict)]
    started = [value for value in started if value is not None]
    run_date = min(started) if started else datetime.datetime.now(datetime.timezone.utc)
    if run_date.tzinfo is not None:
        run_date = run_date.astimezone(datetime.timezone.utc)

    data = {
        "schemaVersion": 1,
        "date": run_date.strftime("%Y-%m-%d %H:%M UTC"),
        "task": {
            "title": _str_or_none(task.get("title")) or "Untitled task",
            "key": _str_or_none(task.get("key")),
            "source": _str_or_none(task.get("source")),
            "prompt": _read_text(os.path.join(run_dir, "task.md")),
        },
        "repo": {
            "name": _str_or_none(repo.get("name")),
            "baseCommit": base_commit,
            "baseCommitShort": base_commit[:7] if base_commit else None,
            "baseBranch": _str_or_none(repo.get("baseBranch")),
            # The ref the runs were based on (origin/HEAD by default), and whether the base has commits no
            # remote has: Kura's code review diffs against the remote's HEAD, so it sees those commits too.
            "baseRef": _str_or_none(repo.get("baseRef")),
            "baseUnpushed": repo.get("baseUnpushed") is True,
            # False: the repository had no origin/HEAD, Kura's code review base, so it skipped reviewing code.
            "originHead": repo.get("originHead") if isinstance(repo.get("originHead"), bool) else None,
        },
        "mode": mode,
        "strategy": strategy,
        "interactive": interactive,
        "baseline": {
            # Kura stepping in during the baseline means enforcement was on: the comparison is not valid.
            "kuraInterventions": len(baseline["interventions"]),
            # Kura's own log: an approval prints nothing, so the transcript alone misses a review that found nothing.
            "kuraLogReviews": baseline_log_reviews,
            "kuraLogCaptured": baseline_log_captured,
            "valid": not baseline["interventions"] and not baseline_log_reviews,
            # Expected under clover-toggle (Kura stays installed, enforcement is off in Clover).
            "kuraLoadedUnexpectedly": strategy == "per-run-settings" and baseline["kuraLoaded"] is True,
        },
        "model": _str_or_none(meta.get("model")),
        # Off (run-pair.sh --no-prompt-cache): the billed costs are already comparable.
        # "hidden" (run-pair.sh, every run dir since the option became the rule): both runs went without the repository's agent rule files.
        "repoRules": _str_or_none(meta.get("repoRules")),
        # "hidden" (run-pair.sh): the operator's own CLAUDE.md was left out of both runs; None: an older run dir.
        "userMemory": _str_or_none(meta.get("userMemory")),
        # prepare --no-tests: both prompts said not to run tests.
        "noTests": meta.get("noTests") is True,
        "settingsUrl": safe_http_url(meta.get("settingsUrl")),
        # Off for older runs: hooks the stream does not attribute count as other hooks.
        "outcome": outcome_summary(runs["with"]),
        # What Kura's Clover context held that the task was picked to touch (prepare --context-target).
        "kuraKnew": kura_target(run_dir),
        # How many tasks compete tried and what Kura found in the others; None for a task the user gave.
        "selection": task_selection(run_dir),
        # Every requirement Clover's reviews raised in each run's session (list_coding_session_requirements), or None.
        "kuraConsidered": kura_considered(run_dir, {side: _str_or_none((runs_meta.get(side) or {}).get("sessionId"))
                                                    if isinstance(runs_meta.get(side), dict) else None
                                                    for side in ("without", "with")},
                                          kura_reviewed=kura_review_clean(runs["with"]),
                                          baseline_cut=isinstance(runs_meta.get("without"), dict) and
                                          runs_meta["without"].get("timedOut") is True),
        # Why Kura's review details could not be fetched (kura_considered.py), or None.
        "kuraConsideredSkipped": considered_skip_reason(run_dir),
        # Review steps of the Kura run that failed open (e.g. the backend did not answer): the comparison is not valid.
        "kuraFailedOpen": kura_log.failed_reviews(runs["with"]["kuraReview"]) if runs["with"].get("kuraReview") else [],
        "runs": runs,
    }
    # The risks step 01 names: the Kura run's own plan threats once each has plain words (so it matches
    # "1 · Plan review"), else outcomes.json's risks.
    plan_risk_list = (data["kuraConsidered"] or {}).get("planRisks") or []
    step_risks = [r["title"] if r["title"][1:2].isupper() else r["title"][:1].lower() + r["title"][1:]
                  for r in plan_risk_list] if plan_risk_list and all(r["judged"] for r in plan_risk_list) else _load_risks(run_dir)
    data["timeline"] = timeline(runs["with"], data["kuraConsidered"], step_risks)
    # Where each of Kura's reviews of the Kura run got to, for "What Kura changed"'s empty lines.
    review = runs["with"].get("kuraReview") or {}
    plan, impl = review.get("plan") or {}, review.get("impl") or {}
    data["planReviewState"] = {True: "approved", False: "not_approved"}.get(plan.get("lastApproved"), "none")
    data["codeReviewState"] = "done" if impl.get("completed") else "unfinished" if impl.get("accepted") else "none"
    return data


# --- rendering ------------------------------------------------------------------

def embed_json(data):
    """JSON safe to place inside a <script> element: no <, >, &, U+2028 or U+2029 left raw."""
    text = json.dumps(data, ensure_ascii=False)
    for raw, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"), (" ", "\\u2029")):
        text = text.replace(raw, escaped)
    return text


def render(data, template_path=TEMPLATE_PATH):
    with open(template_path, encoding="utf-8") as template_file:
        template = template_file.read()
    if template.count(DATA_MARKER) != 1 or template.count(HASH_MARKER) != 1:
        raise ReportError("report template must contain %s and %s exactly once" % (DATA_MARKER, HASH_MARKER))
    app = APP_SCRIPT_PATTERN.search(template)
    if app is None:
        raise ReportError('report template has no <script id="app"> element')
    digest = base64.b64encode(hashlib.sha256(app.group(1).encode("utf-8")).digest()).decode("ascii")
    page = template.replace(HASH_MARKER, digest)
    return page.replace(DATA_MARKER, embed_json(data))


INPUT_FLAGS = {"--considered-without": CONSIDERED_FILES["without"], "--considered-with": CONSIDERED_FILES["with"],
               "--outcomes": OUTCOMES_FILE}
USAGE = ("usage: build_report.py <run-dir> [--considered-without FILE] [--considered-with FILE] [--outcomes FILE]\n"
         "       build_report.py check-outcomes <run-dir>")


def pending_outcomes(data):
    """How many items still wait for the agent's outcomes.json: each needs a plain title and line, and a Required or
    High/Critical one also both sides judged."""
    items = (data.get("kuraConsidered") or {}).get("items") or []
    caught = (data.get("kuraConsidered") or {}).get("codeCaught") or []
    return sum(1 for item in items
               if not item.get("title") or not item.get("plain") or
               (item["needsJudgment"] and None in (item["outcomes"].get("without"), item["outcomes"].get("with")))) + \
        sum(1 for item in caught if not item["judged"]) + \
        sum(1 for risk in (data.get("kuraConsidered") or {}).get("planRisks") or [] if not risk["judged"])


# Words a reader who knows no security terms would not follow (references/writing-outcomes.md).
JARGON = re.compile(r"\b(sanitiz\w*|sanitis\w*|csp|enforc\w*|mitigat\w*|tenant\w*|idor|xss|csrf|authoriz\w*|"
                    r"authenticat\w*|rbac|middleware|endpoints?|payloads?|headers?|sessions?|scopes?|injection|"
                    r"validat\w*|escap(?:e|es|ed|ing)|serializ\w*)\b", re.IGNORECASE)
# A class or function name: CamelCase, snake_case, a call or a dotted name.
CODE_NAME = re.compile(r"\b(?:[a-z]+[A-Z]\w*|[A-Z][a-z]+[A-Z]\w*|\w+_\w+|\w+\(\)|\w+\.\w+\(?)")
MAX_WORDS = 15


def check_outcomes(run_dir):
    """Problems with outcomes.json's wording, one line each: jargon or code names, and
    sentences over MAX_WORDS words. [] when it reads well (or there is no outcomes.json to check)."""
    try:
        with open(os.path.join(run_dir, OUTCOMES_FILE), encoding="utf-8") as outcomes_file:
            found = json.load(outcomes_file)
    except OSError:
        return []
    except ValueError:
        return ["outcomes.json is not valid JSON"]
    if not isinstance(found, dict):
        return ["outcomes.json is not an object"]
    texts = []
    # An older file's "verdict" is ignored: the report no longer shows it.
    problems = []
    texts += [("risks", risk) for risk in (found.get("risks") if isinstance(found.get("risks"), list) else [])]
    for entry in found.get("planRisks") if isinstance(found.get("planRisks"), list) else []:
        if isinstance(entry, dict):
            texts += [("planRisks." + str(entry.get("threat") or "?") + "." + key, entry.get(key)) for key in ("title", "plain")]
    for entry in found.get("requirements") if isinstance(found.get("requirements"), list) else []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("requirement") or "?")
        texts += [(name + "." + key, entry.get(key)) for key in ("title", "plain")]
        for side in ("without", "with"):
            value = entry.get(side) if isinstance(entry.get(side), dict) else {}
            texts.append((name + "." + side + ".plain", value.get("plain")))
            for point in value.get("evidence") if isinstance(value.get("evidence"), list) else []:
                texts.append((name + "." + side + ".evidence",
                              point.get("plain") if isinstance(point, dict) else point))
    for entry in found.get("codeReview") if isinstance(found.get("codeReview"), list) else []:
        if not isinstance(entry, dict):
            continue
        name = "codeReview." + str(entry.get("threat") or "?")
        if entry.get("outcome") not in CODE_OUTCOMES:
            problems.append("%s.outcome: must be fixed, already_safe or not_fixed" % name)
        texts += [(name + "." + key, entry.get(key)) for key in ("title", "plain", "safeBecause")]
    for where, text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        for word in sorted({m.group(0) for m in JARGON.finditer(text)} | {m.group(0) for m in CODE_NAME.finditer(text)}):
            problems.append("%s: plain words instead of \"%s\": %s" % (where, word, text))
        for sentence in re.split(r"(?<=[.!?;])\s+", text.strip()):
            words = len(sentence.split())
            if words > MAX_WORDS:
                problems.append("%s: %d words, at most %d per sentence: %s" % (where, words, MAX_WORDS, sentence))
    return problems


def main(argv):
    if len(argv) == 2 and argv[0] == "check-outcomes":
        problems = check_outcomes(os.path.abspath(argv[1]))
        for problem in problems:
            print("outcomes problem: " + problem)
        print("outcomes check: %s" % ("%d to fix" % len(problems) if problems else "ok"))
        return 1 if problems else 0
    if not argv or len(argv) % 2 != 1:
        print(USAGE, file=sys.stderr)
        return 2
    run_dir = os.path.abspath(argv[0])
    inputs = []
    for flag, path in zip(argv[1::2], argv[2::2]):
        if flag not in INPUT_FLAGS:
            print(USAGE, file=sys.stderr)
            return 2
        inputs.append((path, INPUT_FLAGS[flag]))
    try:
        # list_coding_session_requirements output saved by hand, and the agent's outcomes.json: kept in the run dir.
        for path, name in inputs:
            try:
                shutil.copyfile(path, os.path.join(run_dir, name))
            except OSError as error:
                raise ReportError("could not copy %s into the run dir: %s" % (path, error.strerror or error))
        data = build_data(run_dir)
        html = render(data)
    except ReportError as error:
        print("build_report: %s" % error, file=sys.stderr)
        return 1
    report_path = os.path.join(run_dir, "report.html")
    with open(report_path, "w", encoding="utf-8") as report_file:
        report_file.write(html)
    print(report_path)
    # run-pair.sh finish holds the report back while rows wait for the agent's outcomes.json.
    pending = pending_outcomes(data)
    if pending:
        print("outcomes pending: %d" % pending)
    # The agent's wording, once it wrote outcomes.json: run-pair.sh holds the report until it reads plainly.
    problems = check_outcomes(run_dir)
    for problem in problems:
        print("outcomes problem: " + problem)
    if problems:
        print("outcomes check: %d to fix" % len(problems))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
