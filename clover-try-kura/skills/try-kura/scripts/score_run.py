#!/usr/bin/env python3
"""try-kura: how much Kura did in a "with Kura" run, to pick which task to compare.

  score_run.py score <run dir>            writes <run dir>/score.json, prints one "score:" line
  score_run.py select <run dir>... [--tried <run dir>]...
                                          scores each, writes selection.json into the winner's run dir,
                                          prints "winner: <run dir>"; when Kura found nothing in any run it
                                          could review, prints "nothing found: ..." and a "task" line per run
                                          instead. --tried: a run of an earlier round that found nothing,
                                          counted and listed but never ranked

A run is scored from Kura's own log (with.kura.log: plan denials) and what Clover's reviews raised
(kura-considered.with.json). The runs are ranked by, in order: plan denials, Must or High/Critical
requirements, threats the plan review evaluated, code review threats with their covered candidates,
Optional requirements, then a run that finished ahead of one that hit its time limit. A full tie keeps
the order the runs were given in (the candidates', Clover's data first). Nothing here calls a model.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kura_log  # noqa: E402

HIGH = {"high", "critical"}
SELECTION_FILE = "selection.json"
SCORE_FILE = "score.json"
TIME_LIMIT_NOTE = "; the run hit its time limit"  # in a summary; the report leaves it out


def _load(path):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return None


def _items(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _cost(run_dir):
    """The run's billed cost from its last result event, None when it has none (a run stopped at its limit)."""
    cost = None
    try:
        with open(os.path.join(run_dir, "with.jsonl"), encoding="utf-8") as stream:
            for raw in stream:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "result" and \
                        isinstance(event.get("total_cost_usd"), (int, float)) and \
                        not isinstance(event.get("total_cost_usd"), bool):
                    cost = float(event["total_cost_usd"])
    except OSError:
        pass
    return cost


def score(run_dir):
    meta = _load(os.path.join(run_dir, "meta.json")) or {}
    task = meta.get("task") if isinstance(meta.get("task"), dict) else {}
    run = ((meta.get("runs") or {}).get("with") or {}) if isinstance(meta.get("runs"), dict) else {}
    try:
        with open(os.path.join(run_dir, "with.kura.log"), encoding="utf-8") as log_file:
            log = kura_log.evidence(log_file.readlines())
    except OSError:
        log = kura_log.evidence([])
    denials, code_checks = log["plan"]["denied"], log["impl"]
    details = _load(os.path.join(run_dir, "kura-considered.with.json"))
    session = details if isinstance(details, dict) else {}
    must_high, optional = set(), set()
    plan_threats = 0
    for plan in _items(session.get("plans")):
        plan_threats += len(_items(plan.get("threats")))
        for requirement in _items(plan.get("requirements")):
            name = requirement.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            # One requirement reviewed in several plan versions counts once.
            key = name.strip().casefold()
            if requirement.get("classification") == "Must" or str(requirement.get("priority") or "").lower() in HIGH:
                must_high.add(key)
            else:
                optional.add(key)
    optional -= must_high
    code = _items(session.get("implementation"))
    return {"runDir": run_dir, "title": task.get("title") if isinstance(task.get("title"), str) else os.path.basename(run_dir),
            "denials": denials, "mustHigh": len(must_high), "planThreats": plan_threats,
            # Kura's log may show code review requirements the fetched details lack.
            "codeThreats": len(code) or code_checks["requirements"],
            "covered": sum(len(_items(t.get("covered_candidates"))) for t in code), "optional": len(optional),
            "timedOut": run.get("timedOut") is True, "costUsd": _cost(run_dir),
            # False: what Clover's reviews raised was not fetched, so the zeros above are unknown, not "nothing".
            "detailsLoaded": isinstance(session.get("plans"), list) or isinstance(session.get("implementation"), list),
            "reviewed": bool(log["plan"]["verdicts"] or (code_checks["accepted"] and code_checks["completed"]) or
                             _items(session.get("plans")) or code),
            "reviewPending": code_checks["accepted"] > code_checks["completed"],
            # False: the Kura run never ended (meta.json has no exit code for it).
            "finished": not ("exitCode" in run and run["exitCode"] is None),
            # Not a fair candidate: Kura was not loaded, or a review failed open (Clover did not answer).
            "valid": run.get("kuraLoaded") is True and
            not kura_log.failed_open_lines(os.path.join(run_dir, "with.kura.log"))}


def rank_key(metrics):
    return (metrics.get("valid", True), metrics["denials"], metrics["mustHigh"], metrics["planThreats"],
            metrics["codeThreats"] + metrics["covered"], metrics["optional"], not metrics["timedOut"])


def _count(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


def summary(metrics):
    """One plain line on what Kura did in the run."""
    parts = []
    if metrics["denials"]:
        parts.append("blocked the plan " + ("once" if metrics["denials"] == 1 else "%d times" % metrics["denials"]))
    if metrics["mustHigh"]:
        parts.append("asked for " + _count(metrics["mustHigh"], "required or high-risk fix", "required or high-risk fixes"))
    if metrics["planThreats"]:
        parts.append("found " + _count(metrics["planThreats"], "risk", "risks") + " in the plan")
    if metrics["codeThreats"] or metrics["covered"]:
        parts.append("checked the code for " + _count(metrics["codeThreats"], "risk", "risks"))
    if metrics["optional"]:
        parts.append("made " + _count(metrics["optional"], "suggestion", "suggestions"))
    text = "Kura " + (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) if parts \
        else "Kura found nothing"
    if metrics["timedOut"]:
        text += TIME_LIMIT_NOTE
    if not metrics.get("valid", True):
        text += "; Kura could not review this run, so it was not counted"
    return text + "."


def _sentence(text):
    return text[0].upper() + text[1:] + "."


def found_nothing(metrics):
    """Kura is known to have raised nothing in the run; what a run it could not review shows never counts."""
    return not metrics["valid"] or metrics["detailsLoaded"] and not any(
        metrics[k] for k in ("denials", "mustHigh", "planThreats", "codeThreats", "covered", "optional"))


def nothing_line(metrics):
    """Why a run with no finding has none: only what is true of that run."""
    if not metrics.get("finished", True):
        return "the run did not finish"
    if not metrics["valid"]:
        return "Kura could not review it"
    if metrics["timedOut"]:
        return "the run did not finish"
    if metrics["reviewPending"]:
        return "Kura did not finish reviewing it"
    return "Kura reviewed it and found nothing to add" if metrics["reviewed"] else "Kura did not review it"


def select(scored, tried=()):
    """The selection of the ranked runs, those of an earlier round listed last; None when Kura found nothing."""
    if all(found_nothing(m) for m in scored):
        return None
    # Python's sort is stable, reverse included: a full tie keeps the given order.
    ranked = sorted(scored, key=rank_key, reverse=True)
    winner = ranked[0]
    return {"chosenFrom": len(scored) + len(tried), "winner": winner["runDir"],
            "runs": [dict(m, summary=summary(m), winner=m is winner) for m in ranked] +
            [dict(m, summary=_sentence(nothing_line(m)), winner=False) for m in tried]}


def _write(path, data):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as out:
        json.dump(data, out, indent=2)
    os.replace(temp, path)


def main(argv):
    if len(argv) >= 2 and argv[0] == "score":
        metrics = score(os.path.abspath(argv[1]))
        _write(os.path.join(argv[1], SCORE_FILE), metrics)
        print("score: " + summary(metrics))
        return 0
    if len(argv) >= 2 and argv[0] == "select":
        runs, tried, args = [], [], iter(argv[1:])
        for arg in args:
            earlier = arg == "--tried"
            (tried if earlier else runs).append(score(os.path.abspath(next(args, "") if earlier else arg)))
        selection = select(runs, tried)
        if selection is None:
            print("nothing found: " + ("no task is worth comparing" if any(m["valid"] for m in runs)
                                       else "Kura could not review any of the tasks"))
            for metrics in tried + runs:
                print("task %s: %s" % (metrics["title"], nothing_line(metrics)))
            return 0
        _write(os.path.join(selection["winner"], SELECTION_FILE), selection)
        print("winner: " + selection["winner"])
        for run in selection["runs"][:len(runs)]:
            print("%s %s: %s" % ("chosen" if run["winner"] else "not chosen", run["title"], run["summary"]))
        return 0
    print("usage: score_run.py score <run dir> | select <run dir>... [--tried <run dir>]...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
