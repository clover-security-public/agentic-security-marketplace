#!/usr/bin/env python3
"""Starts the Kura run from the baseline's ORIGINAL plan.

Usage: python3 seed_plan.py <run-dir> <plans-directory> <full|plan>

The seed is the first plan version the baseline wrote, as its transcript
(<run-dir>/without.jsonl, stream-json or an interactive session's) records it:
the first Write of a plan file that succeeded. The plan file itself holds only
the baseline's final version, after any edits it made on its own; the
transcript keeps each version as it was written, in order. The seed is saved
to <run-dir>/plans/seed/<file> (the comparison and the report read it there).
When the transcript shows no plan written (no transcript, or the plan was
written some other way), the seed is the final plan file in plans/without/
(plan.md, else the newest), with a warning.

Writes the Kura run's prompt to <run-dir>/with.task.md (the task from task.md,
the plan as a fenced block, and how to work: write the plan unchanged first,
revise it only if Kura denies it), the seed's run-dir path to
.runner/with.seededFrom and where it came from (transcript | final_file) to
.runner/with.seedSource. Exits 1 with a message when the baseline left no plan.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Files Kura keeps next to a plan: the requirements it raised and the agent's skip reasons. Not plans.
PLAN_SIDECARS = (".clover-requirements.md", ".clover-skips.md")
HOW_TO_WORK = "\n## How to work\n"


def plan_files(run_dir, name):
    """Run-dir paths (plans/<name>/<file>) of the plan files the runner copied for one run, sidecars skipped."""
    directory = os.path.join(run_dir, "plans", name)
    try:
        files = sorted(os.listdir(directory))
    except OSError:
        return []
    return ["plans/%s/%s" % (name, f) for f in files
            if f.lower().endswith(".md") and not f.lower().endswith(PLAN_SIDECARS)
            and os.path.isfile(os.path.join(directory, f))]


def pick_plan(run_dir, files):
    """plan.md (full mode names it), else the most recently written file (plan mode names its own)."""
    for item in files:
        if os.path.basename(item) == "plan.md":
            return item
    if not files:
        return None
    return max(files, key=lambda item: (os.path.getmtime(os.path.join(run_dir, item)), item))


def _interactive(run_dir):
    """Whether the run dir's sessions were interactive (their transcripts are session files, not stream-json)."""
    for path, key in ((os.path.join(run_dir, ".runner", "config.json"), "interactive"),
                      (os.path.join(run_dir, "meta.json"), "interactive")):
        try:
            with open(path) as json_file:
                value = json.load(json_file).get(key)
        except (OSError, ValueError, AttributeError):
            continue
        return value in (True, "true")
    return False


def first_plan(run_dir, plans_rel):
    """(file name, text) of the first plan version the baseline's transcript shows it wrote, or None."""
    import build_report  # here, not at the top: build_report is the larger module, and write_meta imports this one

    events, _, _ = build_report.read_stream(os.path.join(run_dir, "without.jsonl"))
    if not events:
        return None
    if _interactive(run_dir):
        events, _ = build_report.interactive_events(events)
    matcher = build_report.plan_path_matcher(run_dir, "without", plan_files(run_dir, "without"), plans_rel)
    for plan in build_report.extract_events(events, matcher)["plans"]:
        # A version the tool wrote (a failed write is not one), whole (an Edit of an unknown file is a fragment).
        if plan["outcome"] == "accepted" and not plan["partial"] and plan["text"].strip():
            name = os.path.basename(plan["file"] or "") or "plan.md"
            if not name.lower().endswith(".md") or name.lower().endswith(PLAN_SIDECARS):
                name = "plan.md"
            return name, plan["text"]
    return None


def _read_archived(run_dir, relative):
    """The archived plan file's text, or None when it resolves outside plans/without (a symlink the run left)."""
    root = os.path.realpath(os.path.join(run_dir, "plans", "without"))
    path = os.path.realpath(os.path.join(run_dir, relative))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as plan_file:
        return plan_file.read()


def fence_for(text):
    """A backtick fence longer than any backtick run in text, so the text cannot close it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(4, longest + 1)


def task_section(task_md):
    """The task part of the baseline prompt: everything before its last '## How to work' heading."""
    cut = task_md.rfind(HOW_TO_WORK)
    return (task_md[:cut] if cut >= 0 else task_md).rstrip("\n")


def build_prompt(task_md, plan, mode, plans_rel):
    fence = fence_for(plan)
    parts = [
        task_section(task_md),
        "",
        "## The plan to start from",
        "",
        "A developer already wrote this plan for the task. The plan is exactly the text between the two "
        "lines of %d backticks below; nothing after the closing line is part of it." % len(fence),
        "",
        fence + "markdown",
        plan.rstrip("\n"),
        fence,
        "",
        "## How to work",
        "",
        "You are working unattended: nobody will answer questions, so make reasonable assumptions and state them in the plan.",
        "",
    ]
    revise = ("If writing it is denied with security requirements or feedback, revise the plan to address them "
              "(explore the code as needed) and write it again until it is accepted.")
    if mode == "full":
        parts += [
            "1. Start from the developer's plan. Before you change any other file, write it UNCHANGED as Markdown "
            "to `%s/plan.md` with the Write tool. %s" % (plans_rel, revise),
            "2. Implement the accepted plan fully. Follow any requirements or feedback you receive while implementing, "
            "including after you think you are done.",
            "3. Do not commit: leave all your changes in the working tree, where they are compared.",
            "",
            "Work only inside this repository. Never push, never commit, never open a pull request, and never create or switch branches.",
        ]
    else:
        parts += [
            "Produce only an implementation plan, starting from the developer's plan. Write it UNCHANGED as Markdown "
            "to your plan file (plan mode names it; it is in `%s/`) with the Write tool. %s Do not edit any other file, "
            "do not implement anything, and do not commit. Stop as soon as the plan is written and accepted."
            % (plans_rel, revise),
            "",
            "Never push and never open a pull request.",
        ]
    return "\n".join(parts) + "\n"


def main(argv):
    if len(argv) != 3:
        print("usage: seed_plan.py <run-dir> <plans-directory> <full|plan>", file=sys.stderr)
        return 2
    run_dir, plans_rel, mode = argv
    original = first_plan(run_dir, plans_rel)
    name = plan = None
    if original is not None:
        (name, plan), how = original, "transcript"
    else:
        final, how = pick_plan(run_dir, plan_files(run_dir, "without")), "final_file"
        plan = _read_archived(run_dir, final) if final is not None else None
        if plan is not None:
            name = os.path.basename(final)
            print("try-kura: warning: the baseline's transcript shows no plan it wrote, so the Kura run starts from "
                  "the baseline's final plan (%s), which includes any edits the baseline made to it on its own"
                  % final, file=sys.stderr)
    source = None
    if plan is not None:
        # A copy of exactly what the Kura run gets: finish refreshes plans/without from the baseline's worktree.
        seed_dir = os.path.join(run_dir, "plans", "seed")
        os.makedirs(seed_dir, exist_ok=True)
        for old in os.listdir(seed_dir):
            os.remove(os.path.join(seed_dir, old))
        with open(os.path.join(seed_dir, name), "w", encoding="utf-8") as seed_file:
            seed_file.write(plan)
        source = "plans/seed/" + name
    if source is None:
        print("try-kura: the baseline run left no plan file (looked in %s/worktrees/without/%s and %s/plans/without). "
              "The Kura run starts from the baseline's plan: run the baseline first (run --which without), "
              "or prepare a new run dir with --fresh-plan to let the Kura run write its own plan."
              % (run_dir, plans_rel, run_dir), file=sys.stderr)
        return 1
    with open(os.path.join(run_dir, "task.md"), encoding="utf-8") as task_file:
        task_md = task_file.read()
    with open(os.path.join(run_dir, "with.task.md"), "w", encoding="utf-8") as out:
        out.write(build_prompt(task_md, plan, mode, plans_rel))
    with open(os.path.join(run_dir, ".runner", "with.seededFrom"), "w") as out:
        out.write(source + "\n")
    with open(os.path.join(run_dir, ".runner", "with.seedSource"), "w") as out:
        out.write(how + "\n")
    print(source)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
