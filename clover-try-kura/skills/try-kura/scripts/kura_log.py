#!/usr/bin/env python3
"""What Kura's own log says about one run: did it review the plan and the code, or fail open?

Usage: kura_log.py extract <transcript.jsonl> <out> [<kura log>...]
       kura_log.py has-session <session id> [<kura log>...]
       kura_log.py failed-open <run kura log>

`extract` writes the lines of Kura's plugin logs (default: every
.clover-hook.log under ${CLAUDE_CONFIG_DIR:-~/.claude}/plugins/data/) that
belong to the transcript's sessions, so the run dir keeps them after the log
rotates. A line names its session as `session=<id>`; a line without one (the
Write gate's `auth failed`) belongs to the session its process last logged.

A hook that fails open prints nothing, exactly like one that approves, so the
transcript alone cannot tell a review that found nothing from one that never
happened: `evidence` reads that from these lines.
"""
import glob
import json
import os
import re
import sys

LOG_NAMES = (".clover-hook.log", "clover-hook.log")
PID = re.compile(r"\[pid=(\d+)\]")
SESSION = re.compile(r"\bsession=(\S+)")
VERDICT = re.compile(r"\bverdict approved=(true|false) must=(\d+)\b")
EXIT0 = re.compile(r"\baction=exit0 reason=(\S+)")
# Plan review exits that are a judgement, or a plan with nothing to judge; any other exit is a fail-open.
JUDGED_EXITS = ("approved", "reviews_exhausted", "observe_mode")
NOT_FAILURES = JUDGED_EXITS + ("empty_plan", "stop_hook_active_unchanged", "stop_loop_limit")
WRITE_GATE_FAILURES = (
    # The plugin skips a backend that did not answer within the last minute (net.go's backend_unresponsive).
    (re.compile(r"\bshould_review_plan: POST failed\b.*\bdid not answer\b"), "backend_unresponsive"),
    (re.compile(r"\bshould_review_plan: auth failed\b"), "auth_failed"),
    (re.compile(r"\bshould_review_plan: POST failed\b"), "server_unreachable"),
    (re.compile(r"\bshould_review_plan: parse response error\b"), "bad_response"),
)
# The path field runs to the session field after it, so a path with spaces stays whole.
PATH = re.compile(r"\bshould_review_plan: [^=]*?\bpath=(.+?) session=")
# The plans directory the runner gives each run; a review of any other Markdown file is not of the plan.
PLANS_DIR = "/.try-kura/plans/"
NOT_A_PLAN = re.compile(r"\bshould_review_plan: no review needed\b")
# The backend took the plan for review (a verdict follows unless the review fails open).
REVIEW_NEEDED = re.compile(r"\bshould_review_plan: review needed\b")
# Fail-open reasons that mean the Clover backend did not answer (review.go's failureReason, implFailOpen).
BACKEND_DOWN = ("server_unreachable", "backend_unresponsive", "hook_deadline",
                "impl_server_unreachable", "impl_poll_unreachable")
IMPL_FAIL_OPEN = re.compile(r"\bimpl-review: action=fail_open reason=(\S+)")
IMPL_FEATURE_OFF = re.compile(r"\bimpl-review: feature off\b|\baction=(?:skip|drop_pending)\b.*\breason=feature_off")
IMPL_COMPLETED = re.compile(r"\bimpl-review: completed requirements=(\d+)(?:.*?\bpolls=(\d+))?")
# A review the backend runs gives a task: logged pending, polled, then collected. With enforcement off
# it answers the submit at once, completed with no task and no polls: that is no review.
IMPL_TASK = re.compile(r"\bimpl-review: pending task=(\S+)|\baction=(?:collected|keep_pending) task=(\S+)")
IMPL_STEP = re.compile(r": event=\S+ session=\S+ action=(\w+)(?:.*?\breason=(\S+))?")


def default_logs(config_dir=None):
    """Every Kura plugin log, each one's rotated copy (<log>.old, the older lines) first."""
    config_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    found = []
    for name in LOG_NAMES:
        for path in sorted(glob.glob(os.path.join(config_dir, "plugins", "data", "*", name))):
            if os.path.isfile(path + ".old"):
                found.append(path + ".old")
            found.append(path)
    return found


def session_ids(transcript):
    """The session ids of a transcript: stream-json init events, or an interactive session's entries."""
    ids = set()
    try:
        with open(transcript, encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "system" and event.get("subtype") == "init" and isinstance(event.get("session_id"), str):
                    ids.add(event["session_id"])
                elif isinstance(event.get("sessionId"), str):  # an interactive session's transcript
                    ids.add(event["sessionId"])
    except OSError:
        pass
    return ids


def session_lines(log_paths, sessions):
    """The log lines of these sessions, in log order."""
    kept = []
    for path in log_paths:
        try:
            log_file = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        owner = {}  # pid -> the session it last logged
        with log_file:
            for raw in log_file:
                pid = PID.search(raw)
                pid = pid.group(1) if pid else None
                session = SESSION.search(raw)
                if session:
                    if pid:
                        owner[pid] = session.group(1)
                    if session.group(1) in sessions:
                        kept.append(raw)
                elif pid and owner.get(pid) in sessions:
                    kept.append(raw)
    return kept


def _add(items, value):
    if value not in items:
        items.append(value)


def evidence(lines, plans_dir=PLANS_DIR):
    """What the lines show about the plan review and the implementation (code) review.

    A plan-review line counts only when its hook process was reviewing a file
    in plans_dir (or named no file): the Markdown gate reviews every .md write
    on its own, and a verdict on a README says nothing about the plan.
    """
    # denied / lastApproved: how many verdicts denied the plan, and whether the last one approved it.
    plan = {"verdicts": 0, "reviewNeeded": 0, "mustMax": 0, "failOpen": [], "notReviewed": 0, "denied": 0, "lastApproved": None, "lastMust": None}
    impl = {"submitted": 0, "accepted": 0, "completed": 0, "requirements": 0, "failOpen": [], "skipped": [], "featureOff": False}
    reviewing = {}  # pid -> the Markdown file its process is reviewing
    tasks, task_pids = set(), set()  # code reviews the backend ran, and the processes that waited on one
    for raw in lines:
        pid = PID.search(raw)
        pid = pid.group(1) if pid else None
        match = PATH.search(raw)
        if match and pid:
            reviewing[pid] = match.group(1)
        path = reviewing.get(pid)
        # The gate logs the path as the tool gave it: absolute, or relative to the worktree (.try-kura/plans/...).
        relative = path[2:] if path is not None and path.startswith("./") else path
        of_plan = path is None or plans_dir in path or relative.startswith(plans_dir.lstrip("/"))
        match = VERDICT.search(raw)
        if match:
            if of_plan:
                approved, must = match.group(1) == "true", int(match.group(2))
                plan["verdicts"] += 1
                plan["mustMax"] = max(plan["mustMax"], must)
                plan["denied"] += 0 if approved else 1
                plan["lastApproved"], plan["lastMust"] = approved, must
            continue
        if not of_plan and (EXIT0.search(raw) or NOT_A_PLAN.search(raw) or REVIEW_NEEDED.search(raw) or
                            any(pattern.search(raw) for pattern, _ in WRITE_GATE_FAILURES)):
            continue
        match = EXIT0.search(raw)
        if match:
            if match.group(1) not in NOT_FAILURES:
                _add(plan["failOpen"], match.group(1))
            continue
        gate = next((reason for pattern, reason in WRITE_GATE_FAILURES if pattern.search(raw)), None)
        if gate:
            _add(plan["failOpen"], gate)
            continue
        if NOT_A_PLAN.search(raw):
            plan["notReviewed"] += 1
            continue
        if REVIEW_NEEDED.search(raw):
            plan["reviewNeeded"] += 1
            continue
        if IMPL_FEATURE_OFF.search(raw):
            impl["featureOff"] = True
            continue
        match = IMPL_FAIL_OPEN.search(raw)
        if match:
            _add(impl["failOpen"], match.group(1))
            continue
        match = IMPL_TASK.search(raw)
        if match:
            task = match.group(1) or match.group(2)
            if task not in tasks:
                tasks.add(task)
                impl["accepted"] += 1
            if pid:
                task_pids.add(pid)
            if match.group(1):
                continue
        match = IMPL_COMPLETED.search(raw)
        if match:
            # Polled without its pending line (rotated out): still a review the backend ran.
            # An instant reply with requirements is a review too; only an empty instant reply is "enforcement off".
            if pid not in task_pids and (int(match.group(2) or 0) > 0 or int(match.group(1)) > 0):
                impl["accepted"] += 1
            impl["completed"] += 1
            impl["requirements"] += int(match.group(1))
            continue
        match = IMPL_STEP.search(raw)
        if match:
            action, reason = match.group(1), match.group(2)
            if action == "submit":
                impl["submitted"] += 1
            elif action == "skip" and reason == "auth_failed":
                _add(impl["failOpen"], reason)
            elif action == "skip" and reason:
                _add(impl["skipped"], reason)
            elif action == "drop_pending" and reason == "error":
                _add(impl["failOpen"], "poll_error")
    return {"plan": plan, "impl": impl}


def failed_reviews(found):
    """The steps (plan, code) where a review attempt failed open: Kura let the run go on unreviewed, so a
    comparison with such a run is not valid. [{"step", "reasons", "backendDown"}], empty when none did."""
    failed = []
    for step, key in (("plan", "plan"), ("code", "impl")):
        reasons = found[key]["failOpen"]
        if reasons:
            failed.append({"step": step, "reasons": list(reasons),
                           "backendDown": any(reason in BACKEND_DOWN for reason in reasons)})
    return failed


def failed_open_lines(path):
    """One line per review step that failed open in a saved run log; none for a clean or missing log."""
    try:
        with open(path, encoding="utf-8", errors="replace") as log_file:
            found = evidence(log_file.readlines())
    except OSError:
        return []
    return ["kura review not valid: %s: %s (%s)" % (
        item["step"], "backend did not answer" if item["backendDown"] else "failed open", ", ".join(item["reasons"]))
        for item in failed_reviews(found)]


USAGE = ("usage: kura_log.py extract <transcript.jsonl> <out> [<kura log>...] | has-session <session id> "
         "[<kura log>...] | failed-open <run kura log>")


def main(argv):
    if len(argv) == 2 and argv[0] == "failed-open":
        # Exit 1 when a review in the run failed open (the run is not a valid comparison), printing why.
        lines = failed_open_lines(argv[1])
        for text in lines:
            print(text)
        return 1 if lines else 0
    if len(argv) >= 2 and argv[0] == "has-session":
        # Exit 0 when Kura logged this session (its SessionStart hook does at once): Kura is loaded in it.
        return 0 if session_lines(argv[2:] or default_logs(), {argv[1]}) else 1
    if len(argv) < 3 or argv[0] != "extract":
        print(USAGE, file=sys.stderr)
        return 2
    transcript, out, logs = argv[1], argv[2], argv[3:] or default_logs()
    sessions = session_ids(transcript)
    lines = session_lines(logs, sessions) if sessions else []
    # A repeat `finish` may run after Kura's log rotated: the saved lines it no
    # longer holds are older than what it still has, so they go first.
    try:
        with open(out, encoding="utf-8", errors="replace") as saved_file:
            saved = saved_file.readlines()
    except OSError:
        saved = []
    current = set(lines)
    lines = [l for l in saved if l not in current] + lines
    with open(out, "w", encoding="utf-8") as out_file:
        out_file.writelines(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
