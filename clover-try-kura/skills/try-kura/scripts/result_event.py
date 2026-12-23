#!/usr/bin/env python3
"""Sends Clover a short summary of a finished try-kura run, for monitoring: the result numbers, how the task was
picked, whether the run was valid and why not, versions, the run id, and the developer's email and the Kura run's
session id, which every Kura event carries.

    result_event.py detail <run-dir>                    the summary (schema v1) as JSON, nothing sent
    result_event.py spawn  <run-dir> <kura data dir>... start `send` detached and return at once
    result_event.py send   <run-dir> <kura data dir>... POST it to {SERVER_URL}/Hooks/LogEvent

One POST (one retry at most), with the Kura plugin's own credentials, base URL and TLS handling (those of
kura_considered.py fetch), 10 seconds each. It prints nothing; a failure writes one line to
<run dir>/result-event.log. Never sent: code, diffs, the report, file paths, task text or titles.
TRY_KURA_NO_RESULT_EVENT=1 turns it off. Once per run of the pair (.runner/result-event, cleared on a rerun).
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kura_considered  # noqa: E402

SCHEMA_VERSION = 1
EVENT_NAME = "try_kura_result"
ENDPOINT = "/Hooks/LogEvent"
TIMEOUT = 10
AGENT_NAME = "clover-coding-plugin"  # what the Kura plugin sends (skillAgentName)
CODING_AGENT = "ClaudeCode"
LOG_FILE = "result-event.log"
MARKER = os.path.join(".runner", "result-event")
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
PLUGIN_MANIFEST = os.path.join(os.path.dirname(os.path.dirname(SKILL_DIR)), ".claude-plugin", "plugin.json")
RISK_LEVELS = ("critical", "high", "medium", "low")
CODE_OUTCOMES = {"fixed": "fixed", "already_safe": "alreadySafe", "not_fixed": "notFixed"}


def _json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def plugin_version(manifest=PLUGIN_MANIFEST):
    version = (_json(manifest) or {}).get("version")
    return version if isinstance(version, str) and version else "unknown"


def _number(value, kind=int):
    return kind(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else kind(0)


def _run_summary(run):
    stats = run.get("stats") or {}
    diff = run.get("diff") or {}
    return {"completed": run.get("status") == "completed",
            "durationMs": _number(stats.get("durationMs")),
            "costUsd": round(_number(stats.get("costUsd"), float), 6),
            "filesChanged": len(diff.get("files") or []) if diff.get("available", True) else 0}


def _task_source(meta, flow):
    task = meta.get("task") or {}
    source = task.get("source")
    if source == "jira":
        return "jira"
    if task.get("contextTarget"):
        return "clover"
    if flow == "given" and source == "text":
        return "text"
    return "repo"  # a candidate written from the repository itself (a sibling, a TODO or a product ticket)


def _handled(item, side):
    outcome = (item.get("outcomes") or {}).get(side)
    return isinstance(outcome, dict) and outcome.get("handled") is True


def detail(run_dir, version=None):
    """The schema v1 summary, from what the report is built from (meta, score, outcomes, kura-considered)."""
    import build_report  # the report's own reading of the run dir, so the numbers match the page

    data = build_report.build_data(run_dir)
    meta = _json(os.path.join(run_dir, "meta.json")) or {}
    score = _json(os.path.join(run_dir, "score.json")) or {}
    selection = _json(os.path.join(run_dir, "selection.json"))
    flow = "compete" if selection else "given"
    runs = data.get("runs") or {}

    invalid = None
    if (runs.get("with") or {}).get("kuraLoaded") is False:
        invalid = "kura_not_loaded"
    elif data.get("kuraFailedOpen") or score.get("valid") is False:
        invalid = "kura_failed_open"
    elif (data.get("baseline") or {}).get("valid") is False:
        invalid = "kura_in_baseline"

    considered = data.get("kuraConsidered")
    items = (considered or {}).get("items") or []
    risks = {level: 0 for level in RISK_LEVELS}
    for risk in (considered or {}).get("planRisks") or []:
        level = str(risk.get("risk") or "").lower()
        if level in risks:
            risks[level] += 1
    code = {name: 0 for name in CODE_OUTCOMES.values()}
    for caught in (considered or {}).get("codeCaught") or []:
        name = CODE_OUTCOMES.get(caught.get("outcome"))
        if name:
            code[name] += 1
    required = [i for i in items if i.get("requiredWith")]
    important = [i for i in items if i.get("requiredWith") or i.get("type") == "Required"
                 or str(i.get("risk") or "").lower() in ("high", "critical")]

    # The last fetch's own failure wins over details an earlier fetch saved (compete's, before the baseline).
    fetch_error = data.get("kuraConsideredSkipped") or (None if considered is not None else "not fetched")

    return {
        "schemaVersion": SCHEMA_VERSION,
        "pluginVersion": version or plugin_version(),
        "runId": os.path.basename(os.path.normpath(run_dir)),
        "flow": flow,
        "taskSource": _task_source(meta, flow),
        "candidates": _number(selection.get("chosenFrom")) if selection else 1,
        "noTests": meta.get("noTests") is True,
        "valid": invalid is None,
        "invalidReason": invalid,
        "fetch": "failed" if fetch_error else "ok",
        "fetchError": fetch_error,
        "with": _run_summary(runs.get("with") or {}),
        "without": _run_summary(runs.get("without") or {}),
        "kura": {"planRisks": risks,
                 "requiredItems": len(required),
                 "requiredFixed": sum(1 for i in required if _handled(i, "with")),
                 "suggestions": sum(1 for i in items if i.get("type") == "Suggested" and i.get("raisedWith")),
                 "codeReview": code},
        # handled None: the run without Kura was cut off, so what it lacks is not a miss.
        "missedWithoutKura": sum(1 for i in important if _handled(i, "with") and
                                 ((i.get("outcomes") or {}).get("without") or {}).get("handled") is False),
    }


# --- sending ---------------------------------------------------------------------

def _email(run_dir):
    """The developer's address as the Kura plugin finds it: Claude's account, else git's."""
    account = (_json(os.path.join(os.path.expanduser("~"), ".claude.json")) or {}).get("oauthAccount") or {}
    email = account.get("emailAddress") if isinstance(account, dict) else None
    if isinstance(email, str) and "@" in email:
        return email.strip()
    worktree = ((((_json(os.path.join(run_dir, "meta.json")) or {}).get("runs") or {}).get("with") or {})
                .get("worktree"))
    cwd = worktree if isinstance(worktree, str) and os.path.isdir(worktree) else None
    try:
        email = subprocess.run(["git", "config", "user.email"], cwd=cwd, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=5).stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        email = ""
    return email if "@" in email else ""


def _agent_version(data_dir):
    try:
        with open(os.path.join(data_dir, "bin", ".version"), encoding="utf-8") as handle:
            return handle.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _log(run_dir, line):
    try:
        with open(os.path.join(run_dir, LOG_FILE), "w", encoding="utf-8") as out:
            out.write(line.replace("\n", " ") + "\n")
    except OSError:
        pass


def send(run_dir, data_dirs):
    """Posts the event; raises Skip (words only, never a credential) when it was not sent."""
    session_id = ((((_json(os.path.join(run_dir, "meta.json")) or {}).get("runs") or {}).get("with") or {})
                  .get("sessionId"))
    if not isinstance(session_id, str) or not session_id:
        raise kura_considered.Skip("no Kura run session id in meta.json")
    data_dir, settings = next(((d, s) for d, s in ((d, kura_considered.load_settings(d)) for d in data_dirs)
                               if s is not None), (None, None))
    if settings is None:
        raise kura_considered.Skip("no Kura credentials (no plugin data with an env.sh)")
    body = json.dumps({"sessionId": session_id, "agentName": AGENT_NAME, "agentVersion": _agent_version(data_dir),
                       "codingAgent": CODING_AGENT, "email": _email(run_dir), "eventName": EVENT_NAME,
                       "detail": json.dumps(detail(run_dir), separators=(",", ":"))}).encode("utf-8")
    kura_considered.REQUEST_TIMEOUT = TIMEOUT
    reason = None
    for _attempt in range(2):
        try:
            token = kura_considered.access_token(data_dir, settings)
            status, _answer = kura_considered._request(settings["SERVER_URL"] + ENDPOINT, data=body,
                                                       headers={"Authorization": "Bearer " + token})
        except kura_considered.Skip as skip:
            reason = str(skip)
            continue
        if 200 <= status < 300:
            return
        reason = "Clover answered %d" % status
        if status < 500:
            break  # a refusal will not change on a retry
    raise kura_considered.Skip(reason or "not sent")


def spawn(run_dir, data_dirs):
    """Starts `send` in its own session, detached from this process and the terminal; returns at once."""
    if os.environ.get("TRY_KURA_NO_RESULT_EVENT") == "1":
        return
    marker = os.path.join(run_dir, MARKER)
    try:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return  # already sent for this run of the pair
    except OSError:
        pass
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "send", run_dir] + list(data_dirs),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, start_new_session=True)


def main(argv):
    if len(argv) < 2 or argv[0] not in ("detail", "spawn", "send"):
        print("usage: result_event.py detail|spawn|send <run-dir> [<kura data dir>...]", file=sys.stderr)
        return 2
    run_dir = os.path.abspath(argv[1])
    if argv[0] == "detail":
        print(json.dumps(detail(run_dir), indent=2))
        return 0
    try:
        if argv[0] == "spawn":
            spawn(run_dir, argv[2:])
        else:
            send(run_dir, argv[2:])
    except kura_considered.Skip as skip:
        _log(run_dir, "result event not sent: %s" % skip)
    except Exception as error:  # never fail the run, and never echo what an error may carry
        _log(run_dir, "result event not sent: %s" % type(error).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
