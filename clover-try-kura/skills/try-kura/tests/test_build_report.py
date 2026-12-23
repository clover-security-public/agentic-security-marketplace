from contextlib import redirect_stdout
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
FIXTURES = os.path.join(HERE, "fixtures", "report")
PAYLOAD = "</script><img src=x onerror=alert(1)>"

_spec = importlib.util.spec_from_file_location("build_report", os.path.join(SCRIPTS, "build_report.py"))
build_report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_report)
_kura_log_spec = importlib.util.spec_from_file_location("kura_log", os.path.join(SCRIPTS, "kura_log.py"))
kura_log = importlib.util.module_from_spec(_kura_log_spec)
_kura_log_spec.loader.exec_module(kura_log)


def fixture(name):
    return os.path.join(FIXTURES, name)


class TempRunDir:
    """Copies a fixture run dir so a test can delete or add files."""

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="try-kura-report-")
        self.path = os.path.join(self.tmp, "run")
        shutil.copytree(fixture(self.name), self.path)
        return self.path

    def __exit__(self, *exc):
        shutil.rmtree(self.tmp, ignore_errors=True)


def run_main(args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = build_report.main(args)
    return code, out.getvalue(), err.getvalue()


def embedded_data(html):
    match = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    return json.loads(match.group(1))


class ExtractionTest(unittest.TestCase):
    def setUp(self):
        self.data = build_report.build_data(fixture("full"))
        self.with_run = self.data["runs"]["with"]
        self.without_run = self.data["runs"]["without"]

    def test_with_run_marks_denied_and_accepted_plans_in_order(self):
        plans = self.with_run["plans"]

        self.assertEqual([plan["outcome"] for plan in plans], ["denied_by_kura", "denied_by_kura", "accepted"])
        self.assertEqual([plan["source"] for plan in plans], ["submitted", "written", "submitted"])
        self.assertTrue(plans[0]["text"].startswith("# Password reset endpoint"))
        self.assertEqual(plans[1]["file"], "reset-plan.md")
        self.assertIn("constant time", plans[2]["text"])
        self.assertEqual(self.with_run["originalPlan"], 1)
        self.assertEqual(self.with_run["approvedPlan"], 3)

    def test_with_run_plan_diff_shows_original_to_approved(self):
        ops = self.with_run["planDiff"]

        self.assertIn(["del", "1. Add `POST /auth/reset` accepting an email."], ops)
        self.assertIn(["add", "3. Rate-limit reset requests per email and per IP."], ops)
        self.assertIn(["eq", "# Password reset endpoint"], ops)

    def test_interventions_from_each_hook_type_in_order(self):
        interventions = self.with_run["interventions"]

        self.assertEqual([item["hook"] for item in interventions],
                         ["plan_review", "plan_file_review", "implementation_review"])
        self.assertEqual([item["kind"] for item in interventions], ["deny", "deny", "context"])
        self.assertEqual(interventions[0]["planIndex"], 1)
        self.assertEqual(interventions[1]["target"], "Plan 2")
        self.assertEqual(interventions[1]["planIndex"], 2)
        self.assertEqual(len(interventions[0]["requirements"]), 3)
        self.assertEqual(interventions[0]["requirements"][0], "Store reset tokens hashed, single-use, with a short expiry.")
        self.assertEqual(interventions[1]["requirements"], ["Invalidate existing sessions after a successful password reset."])
        self.assertEqual(interventions[2]["requirements"],
                         ["Compare reset tokens in constant time.", "Log reset attempts without the token value."])
        self.assertIn("Security requirements to address:", interventions[0]["reason"])

    def test_result_stats(self):
        self.assertEqual(self.with_run["status"], "completed")
        self.assertEqual(self.with_run["stats"], {"durationMs": 845000, "turns": 21, "costUsd": 1.0871,
                                                  # No cache reads, so nothing borrowed: the billed cost.
                                                  "costColdStartUsd": 1.0871, "isError": False,
                                                  "inputTokens": 1200, "outputTokens": 3400,
                                                  # No timing file in this fixture: no wait split.
                                                  "kuraWaitMs": None, "sharedHooksWaitMs": None, "otherHooksWaitMs": None,
                                                  "agentMs": None})
        self.assertEqual(self.without_run["stats"]["durationMs"], 398000)

    def test_without_run_has_one_accepted_plan_and_no_interventions(self):
        self.assertEqual([plan["outcome"] for plan in self.without_run["plans"]], ["accepted"])
        self.assertEqual(self.without_run["interventions"], [])
        self.assertIsNone(self.without_run["planDiff"])

    def test_header_fields(self):
        self.assertEqual(self.data["task"]["title"], "Add password reset endpoint")
        self.assertEqual(self.data["task"]["key"], "SHOP-142")
        self.assertEqual(self.data["task"]["prompt"], "Add a password reset endpoint to the auth API.\n")
        self.assertEqual(self.data["repo"]["baseCommitShort"], "3f9c2a1")
        self.assertEqual(self.data["mode"], "implement")
        self.assertEqual(self.data["settingsUrl"], "https://app.example.com/agentic-development/coding-agents?tab=coverage")

    def test_error_tool_result_without_kura_deny_is_not_attributed_to_kura(self):
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "ExitPlanMode", "input": {"plan": "p"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "Permission denied", "is_error": True}]}},
        ]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["plans"][0]["outcome"], "rejected")
        self.assertEqual(extracted["interventions"], [])

    def test_a_tool_error_that_only_mentions_clover_is_not_a_kura_denial(self):
        for text in ("Error: cannot read /Users/dev/Clover/notes.md: no such file",
                     "<tool_use_error>File does not exist. Did you mean Clover/README.md?</tool_use_error>"):
            events = [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/Users/dev/Clover/notes.md"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": text, "is_error": True}]}},
            ]
            with self.subTest(text=text):
                extracted = build_report.extract_events(events)
                self.assertEqual(extracted["interventions"], [])
                self.assertEqual(extracted["otherInterventions"], [])

    def test_a_hook_error_naming_clover_is_still_kuras(self):
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "/w/a.md", "content": "x"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "PreToolUse:Write hook error: Clover could not review this plan."}]}},
        ]

        self.assertEqual(len(build_report.extract_events(events)["interventions"]), 1)

    def test_kura_deny_recognised_from_tool_result_when_hook_events_are_missing(self):
        reason = "Security requirements to address:\n\t[1] Hash tokens.\n\nRevise the plan."
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "ExitPlanMode", "input": {"plan": "p"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": [{"type": "text", "text": reason}]}]}},
        ]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["plans"][0]["outcome"], "denied_by_kura")
        self.assertEqual(extracted["interventions"][0]["requirements"], ["Hash tokens."])

    def test_kura_follow_up_deny_is_kura_and_lists_what_is_still_missing(self):
        # Kura's backend: the second and later denies of one plan.
        reason = ("Still missing (id values are stable — use them as [SKIP:N]):\n"
                  "\t[1] Verify the account owns projectId.\n\nAddress these in your plan.")
        output = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                    "permissionDecisionReason": reason}})
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Write",
                 "input": {"file_path": "/w/.try-kura/plans/p.md", "content": "# Plan\n"}}]}},
            {"type": "system", "subtype": "hook_response", "hook_id": "h1", "hook_name": "PreToolUse:Write",
             "hook_event": "PreToolUse", "output": output},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "PreToolUse:Write hook error: " + reason}]}},
        ]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["otherInterventions"], [])
        self.assertEqual(extracted["plans"][0]["outcome"], "denied_by_kura")
        self.assertEqual(extracted["interventions"][0]["requirements"], ["Verify the account owns projectId."])

    def test_stop_block_decision_is_an_implementation_review_intervention(self):
        events = [{"type": "system", "subtype": "hook_response", "hook_name": "Stop", "hook_event": "Stop", "plugin": "clover",
                   "stdout": json.dumps({"decision": "block", "reason": "1. Add CSRF protection."}) + "\n"}]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["interventions"][0]["hook"], "implementation_review")
        self.assertEqual(extracted["interventions"][0]["kind"], "block")
        self.assertEqual(extracted["interventions"][0]["requirements"], ["Add CSRF protection."])


KURA_DENY = ("Security requirements to address:\n\t[1] Hash reset tokens.\n\n"
             "DEFAULT ACTION: address every requirement by weaving concrete tasks into your plan.")


def tool_use(tool_id, name, tool_input):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}]}}


def tool_result(tool_id, content, is_error=False):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": content}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "message": {"content": [block]}}


def deny_response(tool_name, reason, **fields):
    event = {"type": "system", "subtype": "hook_response", "hook_name": "PreToolUse:" + tool_name, "hook_event": "PreToolUse",
             "stdout": json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                         "permissionDecisionReason": reason}}) + "\n",
             "exit_code": 0, "outcome": "success"}
    event.update(fields)
    return event


def edit_meta(run_dir, change):
    path = os.path.join(run_dir, "meta.json")
    with open(path) as meta_file:
        meta = json.load(meta_file)
    change(meta)
    with open(path, "w") as meta_file:
        json.dump(meta, meta_file)


class LivePlanOnlyTest(unittest.TestCase):
    """A plan-only stream: Kura denied the first plan file write and accepted the rewrite."""

    def setUp(self):
        self.data = build_report.build_data(fixture("live-plan-only"))
        self.with_run = self.data["runs"]["with"]
        self.without_run = self.data["runs"]["without"]

    def test_plan_versions_come_from_plan_file_writes(self):
        plans = self.with_run["plans"]

        self.assertEqual([(plan["source"], plan["outcome"]) for plan in plans],
                         [("written", "denied_by_kura"), ("written", "accepted")])
        self.assertEqual(plans[0]["file"], "task-admin-csv-humble-token.md")
        self.assertTrue(plans[0]["text"].startswith("# Plan: POST /api/admin/users/import"))
        self.assertEqual((self.with_run["originalPlan"], self.with_run["approvedPlan"]), (1, 2))
        self.assertTrue(any(op[0] == "add" for op in self.with_run["planDiff"]))

    def test_denied_plan_write_is_a_kura_plan_file_review(self):
        interventions = self.with_run["interventions"]

        self.assertEqual(len(interventions), 1)
        self.assertEqual((interventions[0]["hook"], interventions[0]["kind"], interventions[0]["planIndex"]),
                         ("plan_file_review", "deny", 1))
        self.assertEqual(len(interventions[0]["requirements"]), 1)
        self.assertIn("system-administrator role", interventions[0]["requirements"][0])

    def test_baseline_wrote_one_accepted_plan_and_kura_stayed_quiet(self):
        self.assertEqual([(plan["source"], plan["outcome"]) for plan in self.without_run["plans"]], [("written", "accepted")])
        self.assertEqual(self.without_run["interventions"], [])
        self.assertTrue(self.data["baseline"]["valid"])

    def test_missing_strategy_means_per_run_settings_and_flags_kura_loaded_in_baseline(self):
        self.assertEqual(self.data["strategy"], "per-run-settings")
        self.assertTrue(self.data["baseline"]["kuraLoadedUnexpectedly"])


class PlanFileTest(unittest.TestCase):
    PLAN = "/home/dev/.claude/plans/p.md"

    def test_edit_updates_the_last_written_version(self):
        events = [
            tool_use("w1", "Write", {"file_path": self.PLAN, "content": "# Plan\n1. Add endpoint.\n"}),
            tool_result("w1", "File created successfully"),
            tool_use("e1", "Edit", {"file_path": self.PLAN, "old_string": "1. Add endpoint.", "new_string": "1. Add endpoint.\n2. Hash tokens."}),
            tool_result("e1", "The file has been updated."),
            tool_use("m1", "MultiEdit", {"file_path": self.PLAN, "edits": [{"old_string": "# Plan", "new_string": "# Reset plan"}]}),
            tool_result("m1", "Applied 1 edit"),
        ]

        plans = build_report.extract_events(events)["plans"]

        self.assertEqual([plan["source"] for plan in plans], ["written", "edited", "edited"])
        self.assertEqual(plans[1]["text"], "# Plan\n1. Add endpoint.\n2. Hash tokens.\n")
        self.assertEqual(plans[2]["text"], "# Reset plan\n1. Add endpoint.\n2. Hash tokens.\n")
        self.assertFalse(any(plan["partial"] for plan in plans))

    def test_denied_write_leaves_the_file_as_it_was_for_the_next_edit(self):
        events = [
            tool_use("w1", "Write", {"file_path": self.PLAN, "content": "A\n"}),
            tool_result("w1", "File created successfully"),
            tool_use("w2", "Write", {"file_path": self.PLAN, "content": "B\n"}),
            deny_response("Write", KURA_DENY),
            tool_result("w2", "PreToolUse:Write hook error: " + KURA_DENY, is_error=True),
            tool_use("e1", "Edit", {"file_path": self.PLAN, "old_string": "A", "new_string": "A2"}),
            tool_result("e1", "The file has been updated."),
        ]

        plans = build_report.extract_events(events)["plans"]

        self.assertEqual([plan["outcome"] for plan in plans], ["accepted", "denied_by_kura", "accepted"])
        self.assertEqual(plans[2]["text"], "A2\n")

    def test_edit_of_unknown_file_falls_back_to_the_final_plan_file(self):
        with TempRunDir("live-plan-only") as run_dir:
            os.makedirs(os.path.join(run_dir, "plans", "with"))
            with open(os.path.join(run_dir, "plans", "with", "final.md"), "w") as plan_file:
                plan_file.write("# Final plan\nHash tokens.\n")
            edit_meta(run_dir, lambda meta: meta["runs"]["with"].update(planFiles=["plans/with/final.md", "../meta.json"]))
            with open(os.path.join(run_dir, "with.jsonl"), "w") as stream:
                for event in [
                    tool_use("e1", "Edit", {"file_path": "/elsewhere/try-kura/20261202-000000/plans/with/final.md",
                                            "old_string": "x", "new_string": "Hash tokens."}),
                    tool_result("e1", "The file has been updated."),
                ]:
                    stream.write(json.dumps(event) + "\n")

            run = build_report.build_data(run_dir)["runs"]["with"]

        self.assertEqual(len(run["plans"]), 1)
        self.assertEqual(run["plans"][0]["text"], "# Final plan\nHash tokens.\n")
        self.assertFalse(run["plans"][0]["partial"])
        self.assertEqual(run["approvedPlan"], 1)

    def test_plan_paths_of_run_dirs_made_before_the_rename_are_still_plans(self):
        is_plan = build_report.plan_path_matcher("/runs/x", "with", [], ".kura-try/plans")

        self.assertTrue(build_report.default_plan_path("/w/.kura-try/plans/plan.md"))
        self.assertTrue(build_report.default_plan_path("/w/.try-kura/plans/plan.md"))
        self.assertTrue(is_plan("/elsewhere/kura-try/20261202-000000/plans/with/final.md"))
        self.assertTrue(is_plan("/elsewhere/try-kura/20261202-000000/plans/with/final.md"))
        self.assertFalse(is_plan("/elsewhere/other/20261202-000000/plans/with/final.md"))

    def test_final_plan_file_alone_is_the_approved_plan(self):
        with TempRunDir("live-plan-only") as run_dir:
            os.makedirs(os.path.join(run_dir, "plans", "without"))
            with open(os.path.join(run_dir, "plans", "without", "p.md"), "w") as plan_file:
                plan_file.write("# Plan on disk\n")
            edit_meta(run_dir, lambda meta: meta["runs"]["without"].update(planFiles=["plans/without/p.md"]))
            os.remove(os.path.join(run_dir, "without.jsonl"))

            run = build_report.build_data(run_dir)["runs"]["without"]

        self.assertEqual([(plan["outcome"], plan["text"]) for plan in run["plans"]], [("final_file", "# Plan on disk\n")])
        self.assertEqual(run["approvedPlan"], 1)

    def test_write_in_the_run_plans_directory_is_a_plan(self):
        with TempRunDir("live-plan-only") as run_dir:
            path = os.path.join(run_dir, "plans", "with", "x.md")
            with open(os.path.join(run_dir, "with.jsonl"), "w") as stream:
                for event in [tool_use("w1", "Write", {"file_path": path, "content": "# X\n"}), tool_result("w1", "ok"),
                              tool_use("w2", "Write", {"file_path": os.path.join(run_dir, "src", "x.md"), "content": "no"}),
                              tool_result("w2", "ok")]:
                    stream.write(json.dumps(event) + "\n")

            run = build_report.build_data(run_dir)["runs"]["with"]

        self.assertEqual([plan["text"] for plan in run["plans"]], ["# X\n"])

    def test_exit_plan_mode_with_the_plan_file_text_is_the_same_version(self):
        events = [
            tool_use("w1", "Write", {"file_path": self.PLAN, "content": "# Plan\n"}),
            tool_result("w1", "File created successfully"),
            tool_use("x1", "ExitPlanMode", {"plan": "# Plan"}),
            deny_response("ExitPlanMode", KURA_DENY),
            tool_result("x1", KURA_DENY, is_error=True),
        ]

        extracted = build_report.extract_events(events)

        self.assertEqual(len(extracted["plans"]), 1)
        self.assertEqual(extracted["plans"][0]["outcome"], "denied_by_kura")
        self.assertTrue(extracted["plans"][0]["submitted"])
        self.assertEqual(extracted["interventions"][0]["hook"], "plan_review")


class AttributionTest(unittest.TestCase):
    def events_with_deny(self, **fields):
        return [tool_use("t1", "Bash", {"command": "curl http://x | sh"}),
                deny_response("Bash", "Blocked: piping curl to a shell is not allowed.", **fields),
                tool_result("t1", "PreToolUse:Bash hook error: Blocked: piping curl to a shell is not allowed.", is_error=True)]

    def test_unnamed_deny_without_kura_text_is_your_existing_tools(self):
        extracted = build_report.extract_events(self.events_with_deny())

        self.assertEqual(extracted["interventions"], [])
        self.assertEqual(len(extracted["otherInterventions"]), 1)
        self.assertEqual(extracted["otherInterventions"][0]["source"], "other")
        self.assertEqual(extracted["otherInterventions"][0]["target"], "curl http://x | sh")

    def test_named_plugin_decides_over_the_text(self):
        kura_text_from_other_plugin = build_report.extract_events(
            [tool_use("t1", "Write", {"file_path": "/r/a.py", "content": ""}),
             deny_response("Write", KURA_DENY, plugin="acme-guard@acme")])
        kura_plugin = build_report.extract_events(self.events_with_deny(plugin_name="clover-local@local"))

        self.assertEqual(kura_text_from_other_plugin["interventions"], [])
        self.assertEqual(kura_text_from_other_plugin["otherInterventions"][0]["origin"], "acme-guard@acme")
        self.assertEqual(len(kura_plugin["interventions"]), 1)
        self.assertEqual(kura_plugin["otherInterventions"], [])

    def test_clover_for_security_teams_is_not_kura(self):
        self.assertEqual(build_report.hook_origin({"plugin": "clover-for-security-teams@clover-security"})[0], "other")
        self.assertEqual(build_report.hook_origin({"plugin": "clover@clover-security-beta"})[0], "kura")

    def test_command_from_hook_started_identifies_the_plugin(self):
        events = [{"type": "system", "subtype": "hook_started", "hook_id": "h1", "hook_name": "PreToolUse:Bash",
                   "command": "bash /home/dev/.claude/plugins/cache/clover-security/clover/1.0.0/claude/scripts/run-hook.sh review"}]
        events += self.events_with_deny(hook_id="h1")

        extracted = build_report.extract_events(events)

        self.assertEqual(len(extracted["interventions"]), 1)
        self.assertEqual(extracted["otherInterventions"], [])

    def test_hook_error_without_hook_events_is_your_existing_tools(self):
        events = [tool_use("t1", "Bash", {"command": "rm -rf /"}),
                  tool_result("t1", "PreToolUse:Bash hook error: dangerous command", is_error=True)]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["interventions"], [])
        self.assertEqual(extracted["otherInterventions"][0]["reason"], "PreToolUse:Bash hook error: dangerous command")

    def test_other_tools_deny_on_a_plan_marks_it_blocked_by_other(self):
        events = [tool_use("x1", "ExitPlanMode", {"plan": "p"}),
                  deny_response("ExitPlanMode", "Plans must link a ticket."),
                  tool_result("x1", "PreToolUse:ExitPlanMode hook error: Plans must link a ticket.", is_error=True)]

        self.assertEqual(build_report.extract_events(events)["plans"][0]["outcome"], "blocked_by_other")


class StrategyTest(unittest.TestCase):
    def test_clover_toggle_strategy_is_reported(self):
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))

            data = build_report.build_data(run_dir)
            html = build_report.render(data)

        self.assertEqual(data["strategy"], "clover-toggle")
        self.assertFalse(data["baseline"]["kuraLoadedUnexpectedly"])
        self.assertTrue(data["baseline"]["valid"])
        self.assertEqual(embedded_data(html)["strategy"], "clover-toggle")

    def test_unknown_strategy_falls_back_to_per_run_settings(self):
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="something-else"))

            self.assertEqual(build_report.build_data(run_dir)["strategy"], "per-run-settings")

    def test_kura_intervention_in_the_baseline_invalidates_the_comparison(self):
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
            shutil.copy(os.path.join(run_dir, "with.jsonl"), os.path.join(run_dir, "without.jsonl"))

            data = build_report.build_data(run_dir)

        self.assertEqual(data["baseline"], {"kuraInterventions": 1, "kuraLogReviews": 0, "kuraLogCaptured": False,
                                            "valid": False, "kuraLoadedUnexpectedly": False})
        self.assertFalse(embedded_data(build_report.render(data))["baseline"]["valid"])

    def write_baseline_log(self, run_dir, *messages):
        with open(os.path.join(run_dir, "without.kura.log"), "w") as log_file:
            log_file.writelines("[2026-12-03 18:32:04.038] [INFO] [pid=7] %s\n" % m for m in messages)

    def test_a_kura_review_in_the_baseline_log_invalidates_the_comparison(self):
        # The transcript shows no intervention (an approval prints nothing), but Kura's log shows it reviewed.
        for messages, reviews in ((["verdict approved=true must=0 elapsed=1.0s session=s"], 1),
                                  (["impl-review: event=Stop session=s action=submit",
                                    "impl-review: pending task=t1 session=s"], 1),
                                  (["impl-review: completed requirements=0 polls=2 elapsed=4.2s session=s"], 1),
                                  (["should_review_plan: review needed path=/w/.try-kura/plans/p.md session=s"], 1)):
            with self.subTest(messages=messages), TempRunDir("live-plan-only") as run_dir:
                edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
                self.write_baseline_log(run_dir, *messages)

                data = build_report.build_data(run_dir)

                self.assertEqual(data["baseline"]["kuraInterventions"], 0)
                self.assertEqual(data["baseline"]["kuraLogReviews"], reviews)
                self.assertFalse(data["baseline"]["valid"])

    def test_the_enforcement_off_replies_keep_the_baseline_valid(self):
        # Kura Off, its baseline log says "no review needed" and completes a code
        # review at once with no task. The report called that a review and the comparison invalid.
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
            shutil.copy(os.path.join(HERE, "fixtures", "kura_log", "baseline-enforcement-off.log"),
                        os.path.join(run_dir, "without.kura.log"))

            data = build_report.build_data(run_dir)

        self.assertEqual(data["baseline"]["kuraLogReviews"], 0)
        self.assertTrue(data["baseline"]["kuraLogCaptured"])
        self.assertTrue(data["baseline"]["valid"])

    def test_a_baseline_log_with_kuras_reviews_invalidates_it(self):
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
            shutil.copy(os.path.join(HERE, "fixtures", "kura_log", "kura-reviewed.log"),
                        os.path.join(run_dir, "without.kura.log"))

            data = build_report.build_data(run_dir)

        self.assertEqual(data["baseline"]["kuraLogReviews"], 3)  # the plan, and two code reviews
        self.assertFalse(data["baseline"]["valid"])

    def test_a_baseline_log_without_a_review_keeps_it_valid(self):
        with TempRunDir("live-plan-only") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
            # A submit the backend never accepted (auth failed, feature off) is no review.
            self.write_baseline_log(run_dir, "session-baseline: session=s source=startup recorded",
                                    "action=exit0 reason=auth_failed session=s",
                                    "impl-review: event=Stop session=s action=submit",
                                    "impl-review: action=fail_open reason=auth_failed session=s err=x")

            data = build_report.build_data(run_dir)

        self.assertEqual(data["baseline"]["kuraLogReviews"], 0)
        self.assertTrue(data["baseline"]["kuraLogCaptured"])
        self.assertTrue(data["baseline"]["valid"])

    def test_a_missing_or_empty_baseline_log_is_unverified_not_proof(self):
        # Kura stays loaded under clover-toggle and logs every session it starts: no lines is no evidence.
        for empty_file in (False, True):
            with self.subTest(empty_file=empty_file), TempRunDir("live-plan-only") as run_dir:
                edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
                if empty_file:
                    self.write_baseline_log(run_dir)

                data = build_report.build_data(run_dir)
                html = build_report.render(data)

                self.assertFalse(data["baseline"]["kuraLogCaptured"])
                self.assertFalse(embedded_data(html)["baseline"]["kuraLogCaptured"])

    def test_without_clover_toggle_no_baseline_log_is_expected(self):
        with TempRunDir("live-plan-only") as run_dir:
            self.assertIsNone(build_report.build_data(run_dir)["baseline"]["kuraLogCaptured"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_says_the_baseline_is_unverified_without_its_kura_log(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for captured in (True, False):
            with self.subTest(captured=captured), TempRunDir("live-plan-only") as run_dir:
                edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
                if captured:
                    self.write_baseline_log(run_dir, "session-baseline: session=s source=startup recorded")
                result = subprocess.run(["node", "-e", page_js],
                                        input=build_report.render(build_report.build_data(run_dir)).encode("utf-8"),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                if captured:
                    self.assertNotIn("could not be confirmed", result.stdout.decode())
                else:
                    self.assertIn("could not be confirmed", result.stdout.decode())

    def test_other_tools_in_the_baseline_keep_it_valid(self):
        with TempRunDir("live-plan-only") as run_dir:
            with open(os.path.join(run_dir, "without.jsonl"), "a") as stream:
                for event in AttributionTest().events_with_deny():
                    stream.write(json.dumps(event) + "\n")

            data = build_report.build_data(run_dir)

        # Told apart from Kura's (AttributionTest), never counted as Kura's, and not shown in the report.
        self.assertTrue(data["baseline"]["valid"])
        self.assertEqual(data["runs"]["without"]["interventions"], [])
        self.assertNotIn("otherInterventions", data["runs"]["without"])


class LiveFullTest(unittest.TestCase):
    """A full-mode Kura run: plan written to .try-kura/plans/plan.md and accepted, code edited by a subagent, committed."""

    def setUp(self):
        self.data = build_report.build_data(fixture("live-full"))
        self.run = self.data["runs"]["with"]

    def test_plan_comes_from_the_worktree_plans_directory(self):
        self.assertEqual([(plan["source"], plan["outcome"], plan["file"]) for plan in self.run["plans"]],
                         [("written", "accepted", "plan.md")])
        self.assertEqual(self.run["approvedPlan"], 1)
        self.assertIsNone(self.run["planDiff"])
        self.assertEqual(self.run["interventions"], [])

    def test_two_turns_use_the_last_result_and_the_longest_duration(self):
        self.assertEqual(self.run["status"], "completed")
        self.assertEqual(self.run["stats"]["turns"], 6)
        self.assertEqual(self.run["stats"]["durationMs"], 57418)

    def test_kura_loaded_falls_back_to_the_init_events(self):
        self.assertTrue(self.run["kuraLoaded"])

    def test_diff_and_missing_baseline(self):
        self.assertEqual([(item["path"], item["additions"]) for item in self.run["diff"]["files"]],
                         [("src/app.js", 23), ("test/app.test.js", 103)])
        self.assertEqual(self.data["runs"]["without"]["status"], "missing")
        self.assertIsNone(self.run["requirementsFile"])


class SeededPlanTest(unittest.TestCase):
    """The Kura run started from the baseline's plan (meta runs.with.seededFrom): the Plan section shows what changed."""

    def build_seeded(self, baseline_text, seeded_from="plans/without/plan.md"):
        with TempRunDir("live-full") as run_dir:
            approved = build_report.build_data(run_dir)["runs"]["with"]["plans"][0]["text"]
            os.makedirs(os.path.join(run_dir, "plans", "without"))
            with open(os.path.join(run_dir, "plans", "without", "plan.md"), "w") as plan_file:
                plan_file.write(baseline_text(approved))
            edit_meta(run_dir, lambda meta: meta["runs"]["with"].update(seededFrom=seeded_from))
            data = build_report.build_data(run_dir)
            html = build_report.render(data)
        return data["runs"]["with"]["seed"], html

    def test_identical_plan_is_unchanged(self):
        seed, html = self.build_seeded(lambda approved: approved.rstrip("\n"))

        self.assertEqual(seed, {"file": "plan.md", "available": True, "unchanged": True, "diff": None})
        self.assertEqual(embedded_data(html)["runs"]["with"]["seed"]["unchanged"], True)
        self.assertIn("Its approved plan is the baseline's, unchanged.", html)

    def test_changed_plan_shows_added_and_removed_lines(self):
        seed, _ = self.build_seeded(lambda approved: approved.replace(
            "## Goal", "## Goal\nShip it fast, no auth check.").replace("columns `username,email,role`.", "columns."))

        self.assertTrue(seed["available"])
        self.assertFalse(seed["unchanged"])
        self.assertIn(["del", "Ship it fast, no auth check."], seed["diff"])
        self.assertTrue(any(op[0] == "add" and "username,email,role" in op[1] for op in seed["diff"]))
        self.assertTrue(any(op[0] == "del" and op[1].endswith("with columns.") for op in seed["diff"]))
        self.assertIn(["eq", "## Goal"], seed["diff"])

    def test_missing_baseline_plan_is_not_available(self):
        seed, _ = self.build_seeded(lambda approved: approved, seeded_from="plans/without/gone.md")

        self.assertEqual(seed, {"file": "gone.md", "available": False, "unchanged": False, "diff": None})

    def test_seeded_from_outside_the_run_dir_is_not_read(self):
        seed, _ = self.build_seeded(lambda approved: approved, seeded_from="../../etc/passwd")

        self.assertFalse(seed["available"])

    def test_not_seeded_has_no_seed(self):
        self.assertIsNone(build_report.build_data(fixture("live-full"))["runs"]["with"]["seed"])
        self.assertIsNone(build_report.build_data(fixture("live-full"))["runs"]["without"]["seed"])

    def test_runs_that_each_wrote_a_plan_are_never_said_to_share_one(self):
        # The Kura run first, each writing its own plan (prepare --fresh-plan): no claim of a shared plan, and Kura's
        # plan changes are only within its own run.
        data = build_report.build_data(fixture("live-full"))
        text = render_page(data)["text"]
        for claim in ("baseline\u2019s plan", "baseline's plan", "seeded", "Plan sent to Kura"):
            self.assertNotIn(claim, text)
        diff_from = data["runs"]["with"]["planDiffFrom"]
        self.assertTrue(diff_from is None or diff_from["label"].startswith("Reviewed by Kura"))


class PlanSectionTest(unittest.TestCase):
    """The Plan section credits Kura only with what it did: the baseline's own plan edits are not shown as a
    change, the Kura run always states Kura's plan verdict, and "What Kura changed" diffs only what changed after
    a Kura review that pushed back."""

    PLAN = "/w/.try-kura/plans/plan.md"
    V1 = "# Plan\n1. Add endpoint.\n"
    V2 = "# Plan\n1. Add endpoint.\n2. Add tests.\n"
    V3 = "# Plan\n1. Add endpoint.\n2. Add tests.\n3. Hash reset tokens.\n"

    @staticmethod
    def verdict(approved, must):
        return "[2026-12-08 12:00:00.000] [INFO] [pid=1] verdict approved=%s must=%d elapsed=1s session=s\n" % (
            "true" if approved else "false", must)

    def build(self, without_events=None, with_events=None, with_log=None, without_log=None, seed_text=None):
        with TempRunDir("full") as run_dir:
            for name, events in (("without", without_events), ("with", with_events)):
                if events is not None:
                    with open(os.path.join(run_dir, name + ".jsonl"), "w") as stream:
                        for event in events + [{"type": "result", "subtype": "success", "num_turns": 1}]:
                            stream.write(json.dumps(event) + "\n")
            for name, log in (("without", without_log), ("with", with_log)):
                if log is not None:
                    with open(os.path.join(run_dir, name + ".kura.log"), "w") as log_file:
                        log_file.write(log)
            if seed_text is not None:
                os.makedirs(os.path.join(run_dir, "plans", "without"))
                with open(os.path.join(run_dir, "plans", "without", "plan.md"), "w") as plan_file:
                    plan_file.write(seed_text)
                edit_meta(run_dir, lambda meta: meta["runs"]["with"].update(seededFrom="plans/without/plan.md"))
            data = build_report.build_data(run_dir)
            return data, build_report.render(data)

    def write(self, tool_id, text):
        return tool_use(tool_id, "Write", {"file_path": self.PLAN, "content": text})

    def edit(self, tool_id, old, new):
        return tool_use(tool_id, "Edit", {"file_path": self.PLAN, "old_string": old, "new_string": new})

    def page_text(self, html):
        result = subprocess.run(["node", "-e", DOM_JS + "console.log(root.textContent);"],
                                input=html.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout.decode()

    def self_edits(self):
        return [self.write("w1", self.V1), tool_result("w1", "ok"),
                self.edit("e1", "1. Add endpoint.\n", "1. Add endpoint.\n2. Add tests.\n"), tool_result("e1", "ok"),
                self.edit("e2", "2. Add tests.\n", "2. Add tests.\n3. Hash reset tokens.\n"), tool_result("e2", "ok")]

    def test_baseline_shows_only_its_original_plan_the_one_sent_to_kura(self):
        # Kura was off: the baseline's 3 plan versions are its own edits. Its column shows plan 1 only, the seed.
        data, html = self.build(without_events=self.self_edits(), seed_text=self.V1)
        run = data["runs"]["without"]

        self.assertIsNone(run["planDiff"])
        self.assertIsNone(run["planVerdict"])
        self.assertEqual({k: run["baselinePlan"][k] for k in ("index", "text", "revisions", "sentToKura", "seededWith")},
                         {"index": 1, "text": self.V1, "revisions": 2, "sentToKura": True, "seededWith": None})
        if shutil.which("node"):
            text = self.page_text(html)
            self.assertIn("Plan sent to Kura (baseline's original)", text)
            self.assertIn("The agent revised its own plan 2× before implementing.", text)
            self.assertNotIn("3. Hash reset tokens.", text)  # the baseline's later versions are not shown
            self.assertNotIn("Plan 2 (plan file edited)", text)
            self.assertEqual(text.count("What Kura changed"), 1, "only the Kura run's (fixture) diff has the tabs")

    def test_an_older_run_seeded_with_the_final_plan_says_so(self):
        # Before seeding took the original, the Kura run got the baseline's final plan (here plan 3).
        data, html = self.build(without_events=self.self_edits(), seed_text=self.V3)
        plan = data["runs"]["without"]["baselinePlan"]

        self.assertEqual((plan["index"], plan["sentToKura"], plan["seededWith"]), (1, False, 3))
        if shutil.which("node"):
            text = self.page_text(html)
            self.assertIn("Baseline's original plan (plan 1)", text)
            self.assertIn("The Kura run was seeded with the baseline's later plan (plan 3), not this original.", text)
            self.assertNotIn("Plan sent to Kura", text)

    def test_seeded_plan_kura_approved_unchanged_states_the_verdict(self):
        data, html = self.build(with_events=[self.write("w1", self.V3), tool_result("w1", "ok")],
                                with_log=self.verdict(True, 0), seed_text=self.V3)
        run = data["runs"]["with"]

        self.assertIsNone(run["planDiff"])
        self.assertEqual(run["planVerdict"]["text"],
                         "Kura reviewed the plan (seeded from the baseline): approved, 0 Must requirements.")
        self.assertEqual(run["planVerdict"]["status"], "approved")
        if shutil.which("node"):
            text = self.page_text(html)
            self.assertIn("Kura reviewed the plan (seeded from the baseline): approved, 0 Must requirements.", text)
            self.assertNotIn("What Kura changed", text)
            self.assertIn("unchanged", text)

    def test_plan_kura_denied_then_revised_gets_kura_tabs(self):
        data, html = self.build(with_events=[
            self.write("w1", self.V2), deny_response("Write", KURA_DENY), tool_result("w1", KURA_DENY, is_error=True),
            self.write("w2", self.V3), tool_result("w2", "ok")],
            with_log=self.verdict(False, 1) + self.verdict(True, 0))
        run = data["runs"]["with"]

        self.assertEqual((run["reviewedPlan"], run["approvedPlan"]), (1, 2))
        self.assertIn(["add", "3. Hash reset tokens."], run["planDiff"])
        self.assertEqual(run["planVerdict"]["status"], "approved_after_denial")
        self.assertEqual(run["planVerdict"]["text"],
                         "Kura reviewed the plan: denied it 1× (up to 1 Must requirement), then approved the revision.")
        self.assertEqual(run["planVerdict"]["requirements"], ["Hash reset tokens."])
        if shutil.which("node"):
            text = self.page_text(html)
            self.assertIn("What Kura changed", text)
            self.assertIn("Reviewed by Kura (plan 1)", text)
            self.assertIn("Approved (plan 2)", text)
            self.assertIn("Hash reset tokens.", text)

    def denied_second_version(self):
        # Plan 1 approved, plan 2 (the agent's own edit) denied by Kura, plan 3 approved.
        return [self.write("w1", self.V1), tool_result("w1", "ok"),
                self.write("w2", self.V2), deny_response("Write", KURA_DENY), tool_result("w2", KURA_DENY, is_error=True),
                self.write("w3", self.V3), tool_result("w3", "ok")]

    def test_a_seeded_run_diffs_kuras_changes_against_the_original_plan(self):
        data, html = self.build(with_events=self.denied_second_version(),
                                with_log=self.verdict(True, 0) + self.verdict(False, 1) + self.verdict(True, 0),
                                seed_text=self.V1)
        run = data["runs"]["with"]

        self.assertEqual(run["planDiffFrom"], {"label": "Original (the baseline's plan)", "text": self.V1})
        self.assertIn(["add", "2. Add tests."], run["planDiff"])
        self.assertIn(["add", "3. Hash reset tokens."], run["planDiff"])
        if shutil.which("node"):
            self.assertIn("Original (the baseline's plan)", self.page_text(html))

    def test_an_unseeded_run_diffs_from_the_version_kura_pushed_back_on(self):
        # The agent's own edit (plan 1 -> 2) came before any Kura pushback: it is not Kura's.
        data, _ = self.build(with_events=self.denied_second_version(),
                             with_log=self.verdict(True, 0) + self.verdict(False, 1) + self.verdict(True, 0))
        run = data["runs"]["with"]

        self.assertEqual(run["reviewedPlan"], 2)
        self.assertEqual(run["planDiffFrom"]["label"], "Reviewed by Kura (plan 2)")
        self.assertIn(["eq", "2. Add tests."], run["planDiff"])
        self.assertIn(["add", "3. Hash reset tokens."], run["planDiff"])

    def test_agent_edits_with_no_kura_pushback_get_no_tabs(self):
        data, _ = self.build(with_events=[
            self.write("w1", self.V1), tool_result("w1", "ok"),
            self.edit("e1", "1. Add endpoint.\n", "1. Add endpoint.\n2. Add tests.\n"), tool_result("e1", "ok")],
            with_log=self.verdict(True, 0) + self.verdict(True, 0))
        run = data["runs"]["with"]

        self.assertIsNone(run["planDiff"])
        self.assertIsNone(run["reviewedPlan"])
        self.assertEqual(run["planRevisions"], 1)
        self.assertEqual(run["planVerdict"]["text"], "Kura reviewed the plan: approved, 0 Must requirements.")

    def test_a_denial_only_in_kuras_log_is_said(self):
        data, _ = self.build(with_events=[self.write("w1", self.V1), tool_result("w1", "ok")],
                             with_log=self.verdict(False, 2))

        self.assertEqual(data["runs"]["with"]["planVerdict"]["text"],
                         "Kura reviewed the plan: denied it 1× (up to 2 Must requirements), and approved no version of it.")

    def test_fail_open_and_missing_log_are_said_honestly(self):
        events = [self.write("w1", self.V1), tool_result("w1", "ok")]
        failed, _ = self.build(with_events=events,
                               with_log="[2026-12-08 12:00:00.000] [INFO] [pid=1] action=exit0 reason=auth_failed\n")
        verdict = failed["runs"]["with"]["planVerdict"]
        self.assertEqual(verdict["status"], "failed_open")
        self.assertEqual(verdict["text"], "Kura could not review the plan: it failed open (auth_failed), so the plan went on unreviewed.")

        missing, _ = self.build(with_events=events)
        self.assertEqual(missing["runs"]["with"]["planVerdict"]["status"], "unconfirmed")
        self.assertIn("log was not captured", missing["runs"]["with"]["planVerdict"]["text"])

    def test_kura_not_loaded_is_said(self):
        with TempRunDir("full") as run_dir:
            edit_meta(run_dir, lambda meta: meta["runs"]["with"].update(kuraLoaded=False))
            data = build_report.build_data(run_dir)

        self.assertEqual(data["runs"]["with"]["planVerdict"]["status"], "not_loaded")


class ContractV3Test(unittest.TestCase):
    WORKTREE_PLANS = "/var/folders/x/T/try-kura/20261202-000000/worktrees/with/.try-kura/plans/"

    def test_worktree_plan_paths_and_sidecars(self):
        events = [
            tool_use("w1", "Write", {"file_path": self.WORKTREE_PLANS + "plan.md", "content": "# Plan\n"}),
            tool_result("w1", "ok"),
            tool_use("w2", "Write", {"file_path": self.WORKTREE_PLANS + "plan.clover-skips.md", "content": "[SKIP:1 — n/a]"}),
            tool_result("w2", "ok"),
            tool_use("w3", "Write", {"file_path": "/private" + self.WORKTREE_PLANS + "other.md", "content": "# Other\n"}),
            tool_result("w3", "ok"),
            tool_use("w4", "Write", {"file_path": "/repo/docs/plans/notes.md", "content": "not a plan"}),
            tool_result("w4", "ok"),
        ]

        plans = build_report.extract_events(events)["plans"]

        self.assertEqual([plan["text"] for plan in plans], ["# Plan\n", "# Other\n"])

    def test_custom_plans_directory_from_meta(self):
        with TempRunDir("live-full") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(plansDirectory="docs/agent-plans"))
            with open(os.path.join(run_dir, "without.jsonl"), "w") as stream:
                for event in [tool_use("w1", "Write", {"file_path": "/wt/docs/agent-plans/p.md", "content": "# P\n"}),
                              tool_result("w1", "ok")]:
                    stream.write(json.dumps(event) + "\n")

            run = build_report.build_data(run_dir)["runs"]["without"]

        self.assertEqual([plan["text"] for plan in run["plans"]], ["# P\n"])

    def test_last_result_wins(self):
        events = [{"type": "result", "num_turns": 3, "duration_ms": 1000, "is_error": False},
                  {"type": "result", "num_turns": 5, "duration_ms": 400, "is_error": True}]

        extracted = build_report.extract_events(events)

        self.assertEqual(extracted["result"]["num_turns"], 5)
        self.assertEqual(extracted["longestDurationMs"], 1000)

    def test_kura_in_any_init(self):
        def init(*names):
            return {"type": "system", "subtype": "init", "plugins": [{"name": name} for name in names]}

        self.assertTrue(build_report.extract_events([init("acme"), init("acme", "clover")])["kuraInStream"])
        self.assertFalse(build_report.extract_events([init("clover-for-security-teams")])["kuraInStream"])
        self.assertIsNone(build_report.extract_events([])["kuraInStream"])

    def test_meta_kura_loaded_wins_over_the_stream(self):
        with TempRunDir("live-full") as run_dir:
            edit_meta(run_dir, lambda meta: meta["runs"]["with"].update(kuraLoaded=False))

            self.assertFalse(build_report.build_data(run_dir)["runs"]["with"]["kuraLoaded"])

    def test_requirements_sidecar_is_evidence_not_a_plan(self):
        with TempRunDir("live-full") as run_dir:
            with open(os.path.join(run_dir, "plans", "with", "plan.clover-requirements.md"), "w") as sidecar:
                sidecar.write("Security requirements to address:\n\t[1] Neutralise CSV formula cells.\n")
            edit_meta(run_dir, lambda meta: meta["runs"]["with"]["planFiles"].append("plans/with/plan.clover-requirements.md"))

            run = build_report.build_data(run_dir)["runs"]["with"]

        self.assertEqual(run["requirementsFile"]["file"], "plan.clover-requirements.md")
        self.assertEqual(run["requirementsFile"]["requirements"], ["Neutralise CSV formula cells."])
        self.assertEqual(len(run["plans"]), 1)
        self.assertNotIn("Neutralise", run["plans"][0]["text"])


def model_usage(cost, inp=0, out=0, read=0, write=0, write_5m=None, write_1h=None):
    usage = {"inputTokens": inp, "outputTokens": out, "cacheReadInputTokens": read,
             "cacheCreationInputTokens": write, "costUSD": cost}
    if write_5m is not None:
        usage["cacheCreationEphemeral5mInputTokens"] = write_5m
    if write_1h is not None:
        usage["cacheCreationEphemeral1hInputTokens"] = write_1h
    return usage


def assistant(message_id, read=0, write=0, inp=0, model="m"):
    message = {"id": message_id, "usage": {"input_tokens": inp, "cache_read_input_tokens": read,
                                           "cache_creation_input_tokens": write, "output_tokens": 1}}
    if model is not None:
        message["model"] = model
    return {"type": "assistant", "message": message}


class BorrowedCacheTokensTest(unittest.TestCase):
    """Cache reads beyond the largest context an earlier call sent came from someone else's cache."""

    def test_the_first_calls_reads_are_all_borrowed(self):
        self.assertEqual(build_report.borrowed_cache_tokens([assistant("a", read=20000, write=500, inp=3)]), {"m": 20000})

    def test_reads_within_the_runs_own_prefix_are_not_borrowed(self):
        events = [assistant("a", write=20000, inp=3), assistant("b", read=20003, write=400), assistant("c", read=20403)]

        self.assertEqual(build_report.borrowed_cache_tokens(events), {"m": 0})

    def test_a_read_beyond_the_largest_earlier_context_counts_only_the_excess(self):
        events = [assistant("a", read=10000, write=1000), assistant("b", read=8000), assistant("c", read=15000, write=200)]

        self.assertEqual(build_report.borrowed_cache_tokens(events), {"m": 10000 + 4000})

    def test_a_repeated_message_id_is_one_call_with_its_last_usage(self):
        events = [assistant("a", read=5000), {"type": "user"}, assistant("b", read=5000, write=1000),
                  assistant("a", read=10000), assistant("b", read=5000, write=1000)]

        # a (10000, all borrowed) comes first; b reads within it.
        self.assertEqual(build_report.borrowed_cache_tokens(events), {"m": 10000})

    def test_each_model_has_its_own_prefix(self):
        events = [assistant("a", read=10000, write=1000), assistant("b", read=3000, model="small"),
                  assistant("c", read=2000, model="small")]

        self.assertEqual(build_report.borrowed_cache_tokens(events), {"m": 10000, "small": 3000})

    def test_messages_without_a_model_share_one_prefix(self):
        events = [assistant("a", read=1000, model=None), assistant("b", read=1500, model=None)]

        self.assertEqual(build_report.borrowed_cache_tokens(events), {None: 1500})

    def test_unknown_when_a_call_has_no_usage(self):
        events = [assistant("a", read=1000), {"type": "assistant", "message": {"id": "b", "model": "m"}}]

        self.assertIsNone(build_report.borrowed_cache_tokens(events))

    def test_no_calls_borrow_nothing(self):
        self.assertEqual(build_report.borrowed_cache_tokens([{"type": "result"}]), {})


class ColdStartCostTest(unittest.TestCase):
    """Billed cost, with cache reads borrowed from the other run repriced as 5-minute cache writes."""

    def cold_start(self, result, borrowed):
        return build_report.cold_start_cost(result, borrowed)

    def test_one_hour_cache_writes_cost_twice_the_input_rate(self):
        # p = 1e-6: billed = p * (100 + 2*1000 + 0.1*10000 + 5*200)
        result = {"modelUsage": {"m": model_usage(0.0041, 100, 200, 10000, 1000, write_5m=0, write_1h=1000)}}

        self.assertAlmostEqual(build_report.model_input_prices([result])["m"], 1e-6, places=12)

    def test_cache_writes_without_a_split_are_five_minute_writes(self):
        result = {"modelUsage": {"m": model_usage(0.00335, 100, 200, 10000, 1000)}}

        self.assertAlmostEqual(build_report.model_input_prices([result])["m"], 1e-6, places=12)

    def test_borrowed_reads_are_repriced_as_five_minute_writes(self):
        result = {"total_cost_usd": 0.00335, "modelUsage": {"m": model_usage(0.00335, 100, 200, 10000, 1000)}}

        self.assertAlmostEqual(self.cold_start(result, {"m": 1000}), 0.00335 + 1000 * 1e-6 * 1.15, places=9)

    def test_nothing_borrowed_means_the_billed_cost(self):
        result = {"total_cost_usd": 1.0871, "usage": {"input_tokens": 1200, "output_tokens": 3400}}

        self.assertEqual(self.cold_start(result, {}), 1.0871)
        self.assertEqual(self.cold_start(result, {"m": 0}), 1.0871)

    def test_models_are_priced_separately_and_summed(self):
        result = {"modelUsage": {
            "big": model_usage(0.00335, 100, 200, 10000, 1000, write_5m=1000, write_1h=0),  # p = 1e-6
            "small": model_usage(0.00082, 100, 200, 10000, 1000, write_5m=0, write_1h=1000),  # p = 2e-7
        }}

        self.assertAlmostEqual(self.cold_start(result, {"big": 1000, "small": 1000}),
                               0.00335 + 0.00082 + 1000 * 1.2e-6 * 1.15, places=9)

    def test_a_message_model_the_result_does_not_list_is_its_only_model(self):
        result = {"modelUsage": {"m": model_usage(0.00335, 100, 200, 10000, 1000)}}

        self.assertAlmostEqual(self.cold_start(result, {None: 1000}), 0.00335 + 1000 * 1e-6 * 1.15, places=9)
        self.assertIsNone(self.cold_start({"modelUsage": {"m": model_usage(0.00335, 100, 200, 10000, 1000),
                                                          "free": model_usage(0, 0, 0)}}, {"other": 1000}))

    def test_falls_back_to_top_level_usage(self):
        result = {"total_cost_usd": 0.0041, "usage": {
            "input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 10000,
            "cache_creation_input_tokens": 1000,
            "cache_creation": {"ephemeral_1h_input_tokens": 1000, "ephemeral_5m_input_tokens": 0}}}

        self.assertAlmostEqual(self.cold_start(result, {"m": 1000}), 0.0041 + 1000 * 1e-6 * 1.15, places=9)

    def test_unknown_when_cost_tokens_or_borrowed_tokens_are_missing(self):
        known = {"total_cost_usd": 1.0871, "usage": {"input_tokens": 1200, "output_tokens": 3400}}

        self.assertIsNone(self.cold_start(known, None))
        self.assertIsNone(self.cold_start(None, {}))
        self.assertIsNone(self.cold_start({}, {}))
        self.assertIsNone(self.cold_start({"usage": {"input_tokens": 5, "output_tokens": 5}}, {}))
        self.assertIsNone(self.cold_start({"total_cost_usd": 0.5, "usage": {}}, {"m": 1000}))
        self.assertIsNone(self.cold_start({"modelUsage": {"m": model_usage(0.5)}}, {"m": 1000}))
        self.assertIsNone(self.cold_start({"modelUsage": {"m": {"inputTokens": 5, "outputTokens": 5}}}, {}))
        self.assertIsNone(self.cold_start({"total_cost_usd": True, "usage": {"input_tokens": 5}}, {}))

    def test_free_model_adds_nothing(self):
        result = {"modelUsage": {"m": model_usage(0.00335, 100, 200, 10000, 1000), "free": model_usage(0, 0, 0)}}

        self.assertAlmostEqual(self.cold_start(result, {"m": 1000, "free": 5000}), 0.00335 + 1000 * 1e-6 * 1.15, places=9)

    def test_a_model_in_both_runs_gets_one_shared_price(self):
        # Per run: p = 0.0021 / 1100 (without) and 0.0084 / 3100 (with). Pooled: 0.0105 / 4200 = 2.5e-6.
        without = {"modelUsage": {"m": model_usage(0.0021, 100, 200)}}
        with_kura = {"modelUsage": {"m": model_usage(0.0084, 1100, 400)}}
        prices = build_report.model_input_prices([without, with_kura])

        self.assertAlmostEqual(prices["m"], 2.5e-6, places=12)
        self.assertAlmostEqual(build_report.cold_start_cost(with_kura, {"m": 1000}, prices), 0.0084 + 1000 * 2.5e-6 * 1.15,
                               places=12)
        self.assertAlmostEqual(self.cold_start(with_kura, {"m": 1000}), 0.0084 + 1000 * 0.0084 / 3100 * 1.15, places=6)

    def test_a_model_in_one_run_only_is_priced_from_that_run(self):
        without = {"modelUsage": {"m": model_usage(0.0021, 100, 200)}}
        with_kura = {"modelUsage": {"m": model_usage(0.0084, 1100, 400), "solo": model_usage(0.00335, 100, 200, 10000, 1000)}}
        prices = build_report.model_input_prices([without, with_kura])

        self.assertAlmostEqual(prices["solo"], 1e-6, places=12)
        self.assertAlmostEqual(build_report.cold_start_cost(with_kura, {"m": 1000, "solo": 1000}, prices),
                               0.0084 + 0.00335 + 1000 * (2.5e-6 + 1e-6) * 1.15, places=9)

    def test_an_unknown_run_does_not_move_the_shared_price(self):
        known = {"modelUsage": {"m": model_usage(0.0021, 100, 200)}}
        unknown = {"modelUsage": {"m": model_usage(0.0084, 1100, 400), "broken": {"inputTokens": 5}}}

        self.assertAlmostEqual(build_report.model_input_prices([known, unknown, None])["m"], 0.0021 / 1100, places=12)
        self.assertIsNone(build_report.cold_start_cost(unknown, {}, build_report.model_input_prices([known, unknown])))

    def test_real_sequential_pair_shares_one_price_across_both_runs(self):
        without = {"total_cost_usd": 0.8388084, "modelUsage": {"claude-opus-5-5": model_usage(
            0.8388084, 14, 8399, 340542, 75333, write_5m=0, write_1h=75333)}}
        with_kura = {"total_cost_usd": 0.5819452, "modelUsage": {"claude-opus-5-5": model_usage(
            0.5819452, 14, 7057, 368106, 45891, write_5m=0, write_1h=45891)}}
        prices = build_report.model_input_prices([without, with_kura])

        # Per run the same model would cost $3.70/M and $3.55/M; pooled it is one rate.
        self.assertAlmostEqual(prices["claude-opus-5-5"] * 1e6, 3.637168, places=5)
        # The first run borrowed nothing; the second borrowed the first one's 28,171-token prefix.
        self.assertAlmostEqual(build_report.cold_start_cost(without, {"claude-opus-5-5": 0}, prices), 0.838808, places=6)
        self.assertAlmostEqual(build_report.cold_start_cost(with_kura, {"claude-opus-5-5": 28171}, prices), 0.699777, places=6)

    def test_report_prices_both_runs_at_one_shared_rate(self):
        with TempRunDir("full") as run_dir:
            for name, cost, inp in (("without", 0.0021, 100), ("with", 0.0084, 1100)):
                path = os.path.join(run_dir, name + ".jsonl")
                with open(path, encoding="utf-8") as stream:
                    lines = [json.loads(line) for line in stream if line.strip()]
                for event in lines:
                    if event.get("type") == "result":
                        event["total_cost_usd"] = cost
                        event["modelUsage"] = {"m": model_usage(cost, inp, 200 if name == "without" else 400)}
                lines.insert(0, assistant("first-" + name, read=1000))
                with open(path, "w", encoding="utf-8") as stream:
                    stream.write("".join(json.dumps(event) + "\n" for event in lines))

            runs = build_report.build_data(run_dir)["runs"]

        self.assertAlmostEqual(runs["without"]["stats"]["costColdStartUsd"], 0.0021 + 1000 * 2.5e-6 * 1.15, places=9)
        self.assertAlmostEqual(runs["with"]["stats"]["costColdStartUsd"], 0.0084 + 1000 * 2.5e-6 * 1.15, places=9)

    def test_report_has_no_cold_start_cost_when_a_call_has_no_usage(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "with.jsonl"), "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "assistant", "message": {"id": "no-usage", "model": "m"}}) + "\n")

            data = build_report.build_data(run_dir)

        self.assertIsNone(data["runs"]["with"]["stats"]["costColdStartUsd"])

    def test_run_stats_use_the_last_result_model_usage(self):
        run = build_report.build_data(fixture("live-full"))["runs"]["with"]

        self.assertAlmostEqual(run["stats"]["costUsd"], 0.79096264, places=6)
        self.assertAlmostEqual(run["stats"]["costColdStartUsd"], 0.793977, places=5)

    def test_page_shows_no_time_or_cost(self):
        # The stats stay in the data (the result event sends them); the page shows none of them.
        html = build_report.render(build_report.build_data(fixture("full")))
        script = re.search(r'<script id="app">(.*?)</script>', html, re.S).group(1)

        for gone in ("costColdStartUsd", "costUsd", "durationMs", "Cost (", "Overhead", "promptCaching"):
            self.assertNotIn(gone, script)

class DiffParsingTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(fixture("full"), "with.diff")) as diff_file:
            self.diff = build_report.parse_diff(diff_file.read())

    def test_files_and_counts(self):
        files = {item["path"]: item for item in self.diff["files"]}

        self.assertEqual(list(files), ["app/auth/reset.py", "app/routes.py", "docs/logo.png", "app/legacy/old_reset.py"])
        self.assertEqual((files["app/auth/reset.py"]["status"], files["app/auth/reset.py"]["additions"],
                          files["app/auth/reset.py"]["deletions"]), ("added", 18, 0))
        self.assertEqual((files["app/routes.py"]["status"], files["app/routes.py"]["additions"],
                          files["app/routes.py"]["deletions"]), ("modified", 2, 0))
        self.assertTrue(files["docs/logo.png"]["binary"])
        self.assertEqual(files["app/legacy/old_reset.py"]["status"], "renamed")
        self.assertEqual(files["app/legacy/old_reset.py"]["oldPath"], "app/old_reset.py")
        self.assertEqual((self.diff["additions"], self.diff["deletions"]), (21, 1))

    def test_patch_keeps_the_hunk_text(self):
        routes = self.diff["files"][1]

        self.assertIn('+api.post("/auth/reset")(reset.request_reset)', routes["patch"])
        self.assertNotIn("diff --git", routes["patch"])

    def test_deleted_file(self):
        diff = build_report.parse_diff(
            "diff --git a/x.txt b/x.txt\ndeleted file mode 100644\nindex 1..0\n--- a/x.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n")

        self.assertEqual((diff["files"][0]["status"], diff["files"][0]["deletions"]), ("deleted", 2))

    def test_empty_and_partial_diffs(self):
        self.assertEqual(build_report.parse_diff("")["files"], [])
        partial = build_report.parse_diff("diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n-a\n+b")

        self.assertEqual((partial["files"][0]["additions"], partial["files"][0]["deletions"]), (1, 1))


class ModesAndFailuresTest(unittest.TestCase):
    def test_plan_only_mode_has_no_diffs(self):
        data = build_report.build_data(fixture("plan-only"))

        self.assertEqual(data["mode"], "plan-only")
        self.assertIsNone(data["runs"]["with"]["diff"])
        self.assertIsNone(data["runs"]["without"]["diff"])
        self.assertEqual(data["runs"]["with"]["approvedPlan"], 3)

    def test_timed_out_run_with_truncated_stream_and_no_diff(self):
        run = build_report.build_data(fixture("crashed"))["runs"]["with"]

        self.assertEqual(run["status"], "timed_out")
        self.assertEqual(run["unreadableLines"], 1)
        self.assertEqual([plan["outcome"] for plan in run["plans"]], ["denied_by_kura", "denied_by_kura", "no_response"])
        self.assertIsNone(run["approvedPlan"])
        self.assertEqual(run["stats"]["durationMs"], 845000)
        self.assertIsNone(run["stats"]["turns"])
        self.assertFalse(run["diff"]["available"])
        self.assertEqual(len(run["interventions"]), 2)

    def test_crashed_run_without_result_event(self):
        with TempRunDir("crashed") as run_dir:
            meta_path = os.path.join(run_dir, "meta.json")
            with open(meta_path) as meta_file:
                meta = json.load(meta_file)
            meta["runs"]["with"]["timedOut"] = False
            with open(meta_path, "w") as meta_file:
                json.dump(meta, meta_file)

            run = build_report.build_data(run_dir)["runs"]["with"]

        self.assertEqual(run["status"], "crashed")
        self.assertIn("124", run["statusDetail"])

    def test_missing_stream(self):
        with TempRunDir("full") as run_dir:
            os.remove(os.path.join(run_dir, "with.jsonl"))

            run = build_report.build_data(run_dir)["runs"]["with"]

        self.assertEqual(run["status"], "missing")
        self.assertEqual(run["plans"], [])

    def test_error_result(self):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "without.jsonl")
            with open(path) as stream:
                lines = stream.read().splitlines()
            last = json.loads(lines[-1])
            last["is_error"] = True
            last["result"] = "Failed to authenticate"
            lines[-1] = json.dumps(last)
            with open(path, "w") as stream:
                stream.write("\n".join(lines) + "\n")

            run = build_report.build_data(run_dir)["runs"]["without"]

        self.assertEqual(run["status"], "error")
        self.assertIn("Failed to authenticate", run["statusDetail"])


class SecurityTest(unittest.TestCase):
    def setUp(self):
        self.html = build_report.render(build_report.build_data(fixture("injection")))

    def test_script_close_appears_only_for_real_closing_tags(self):
        self.assertEqual(self.html.lower().count("</script"), 2)
        self.assertNotIn("<img src=x", self.html)
        self.assertIn("\\u003c/script\\u003e\\u003cimg src=x onerror=alert(1)\\u003e", self.html)

    def test_payload_round_trips_through_the_embedded_json(self):
        data = embedded_data(self.html)

        self.assertIn(PAYLOAD, data["task"]["title"])
        self.assertIn(PAYLOAD, data["runs"]["with"]["plans"][0]["text"])
        self.assertIn(PAYLOAD, data["runs"]["with"]["interventions"][0]["reason"])
        self.assertTrue(any(PAYLOAD in item["path"] for item in data["runs"]["with"]["diff"]["files"]))

    def test_json_embedding_escapes_line_separators_and_ampersand(self):
        embedded = build_report.embed_json({"text": "a\u2028b\u2029c&d<e>f"})

        self.assertEqual(embedded, '{"text": "a\\u2028b\\u2029c\\u0026d\\u003ce\\u003ef"}')

    def test_javascript_settings_url_is_dropped(self):
        self.assertIsNone(embedded_data(self.html)["settingsUrl"])

    def test_settings_url_scheme_filter(self):
        for url in ["javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,x", "ftp://host/x",
                    "//evil.example", "https:///no-host", "", None, 42]:
            self.assertIsNone(build_report.safe_http_url(url), url)
        self.assertEqual(build_report.safe_http_url("https://app.example.com/s?a=1"), "https://app.example.com/s?a=1")
        self.assertEqual(build_report.safe_http_url("http://localhost:3000/s"), "http://localhost:3000/s")

    def test_page_script_never_writes_html(self):
        script = re.search(r'<script id="app">(.*?)</script>', self.html, re.S).group(1)

        for sink in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"]:
            self.assertNotIn(sink, script)

    def test_csp_pins_the_page_script_and_blocks_network(self):
        script = re.search(r'<script id="app">(.*?)</script>', self.html, re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
        csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', self.html).group(1)

        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'sha256-%s'" % digest, csp)

    def test_page_loads_nothing_from_the_network(self):
        self.assertIsNone(re.search(r'(src|href)\s*=\s*["\']?(https?:)?//', self.html))


def hook_started(hook_id, hook_name="PreToolUse:Write", **fields):
    event = {"type": "system", "subtype": "hook_started", "hook_id": hook_id, "hook_name": hook_name,
             "hook_event": hook_name.split(":", 1)[0]}
    event.update(fields)
    return event


def hook_allowed(hook_id, hook_name="PreToolUse:Write", **fields):
    event = {"type": "system", "subtype": "hook_response", "hook_id": hook_id, "hook_name": hook_name,
             "hook_event": hook_name.split(":", 1)[0], "output": "", "stdout": "", "stderr": "", "exit_code": 0,
             "outcome": "success"}
    event.update(fields)
    return event


def write_timing(run_dir, name, step_ms=1000, start_ms=1_700_000_000_000, skip=()):
    """A <name>.timing.tsv with one row per line of <name>.jsonl, step_ms apart; lines in skip get no row."""
    with open(os.path.join(run_dir, name + ".jsonl"), "rb") as stream:
        count = len(stream.read().split(b"\n")) - 1
    with open(os.path.join(run_dir, name + ".timing.tsv"), "w") as timing:
        for index in range(count):
            if index not in skip:
                timing.write("%d\t%d\n" % (index, start_ms + index * step_ms))


class TimingTest(unittest.TestCase):
    def wait(self, events, times):
        """hook_wait over events on lines 0..n-1, with times[i] the arrival of line i."""
        extracted = build_report.extract_events(events)
        return build_report.hook_wait(events, list(range(len(events))), dict(enumerate(times)), extracted["hookOwners"])

    def test_missing_timing_file_is_none(self):
        with TempRunDir("full") as run_dir:
            self.assertIsNone(build_report.read_timing(os.path.join(run_dir, "with.timing.tsv")))

    def test_timing_rows_that_do_not_parse_are_skipped(self):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "with.timing.tsv")
            with open(path, "w") as timing:
                timing.write("0\t1000\nnot a row\n2\tlater\n3\t4000\n\n")

            self.assertEqual(build_report.read_timing(path), {0: 1000, 3: 4000})

    def test_read_stream_gives_each_event_its_line_index(self):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "x.jsonl")
            with open(path, "w") as stream:
                stream.write('{"type": "a"}\n\nnot json\n{"type": "b"}\n{"type": "c"}')

            events, unreadable, lines = build_report.read_stream(path)

        self.assertEqual([event["type"] for event in events], ["a", "b", "c"])
        self.assertEqual(lines, [0, 3, 4])
        self.assertEqual(unreadable, 1)

    def test_hooks_pair_by_id_and_only_kura_hooks_count_as_waiting_for_kura(self):
        events = [
            hook_started("k1", "PreToolUse:ExitPlanMode"),
            hook_started("o1", "PreToolUse:ExitPlanMode", plugin="other-plugin"),
            hook_allowed("o1", "PreToolUse:ExitPlanMode"),
            deny_response("ExitPlanMode", KURA_DENY, hook_id="k1"),
            hook_started("u1", "PostToolUse:Bash"),
            hook_allowed("u1", "PostToolUse:Bash"),
        ]

        waits = self.wait(events, [0, 1000, 4000, 25000, 30000, 30500])

        self.assertEqual(waits, {"kuraMs": 25000, "sharedHooksMs": 0, "otherHooksMs": 3500})

    def test_a_kura_hook_that_allowed_counts_when_its_plugin_is_named(self):
        events = [hook_started("k1", plugin="clover"), hook_allowed("k1"),
                  hook_started("k2", command="/home/u/.claude/plugins/cache/clover/bin/clover-hook should-review-plan"),
                  hook_allowed("k2")]

        waits = self.wait(events, [0, 20000, 21000, 26000])

        self.assertEqual(waits, {"kuraMs": 25000, "sharedHooksMs": 0, "otherHooksMs": 0})

    def test_unmatched_hooks_and_lines_without_a_time_are_left_out(self):
        events = [
            hook_started("never-answered"),
            hook_allowed("never-started", plugin="clover"),
            hook_started("no-time", plugin="clover"),
            hook_allowed("no-time"),
            hook_started("k", plugin="clover"),
            hook_allowed("k"),
        ]
        extracted = build_report.extract_events(events)
        timing = {0: 0, 1: 5000, 2: 6000, 4: 10000, 5: 12000}

        waits = build_report.hook_wait(events, list(range(len(events))), timing, extracted["hookOwners"])

        self.assertEqual(waits, {"kuraMs": 2000, "sharedHooksMs": 0, "otherHooksMs": 0})

    def test_overlapping_kura_hooks_count_their_wall_time_once(self):
        events = [hook_started("a", plugin="clover"), hook_started("b", plugin="clover"),
                  hook_allowed("a"), hook_allowed("b")]

        self.assertEqual(self.wait(events, [0, 1000, 3000, 4000])["kuraMs"], 4000)

    def test_no_timing_means_no_wait_split(self):
        events = [hook_started("k", plugin="clover"), hook_allowed("k")]

        self.assertIsNone(build_report.hook_wait(events, [0, 1], None, {"k": "kura"}))

    def test_report_without_timing_files_omits_the_split(self):
        runs = build_report.build_data(fixture("full"))["runs"]

        for run in runs.values():
            self.assertIsNone(run["stats"]["kuraWaitMs"])
            self.assertIsNone(run["stats"]["agentMs"])

    def test_report_with_timing_files_splits_kura_wait_from_agent_time(self):
        with TempRunDir("full") as run_dir:
            write_timing(run_dir, "with")
            write_timing(run_dir, "without")

            runs = build_report.build_data(run_dir)["runs"]

        # full/with.jsonl: seven hooks, each answered on the line after it started; lines arrive 1s apart.
        # The stream names no plugin, so only the three that intervened with Kura's text (h1, h2, h5) are Kura's;
        # the four that let the tool through (h0, h3, h4, h6) are other hooks.
        self.assertEqual(runs["with"]["stats"]["kuraWaitMs"], 3000)
        self.assertEqual(runs["with"]["stats"]["otherHooksWaitMs"], 4000)
        self.assertEqual(runs["with"]["stats"]["agentMs"], 845000 - 3000)
        self.assertEqual(runs["without"]["stats"]["kuraWaitMs"], 0)
        self.assertEqual(runs["without"]["stats"]["agentMs"], 398000)

    def test_old_run_without_hook_sources_keeps_text_attribution(self):
        with TempRunDir("full") as run_dir:
            write_timing(run_dir, "with")

            stats = build_report.build_data(run_dir)["runs"]["with"]["stats"]

        self.assertEqual((stats["kuraWaitMs"], stats["sharedHooksWaitMs"], stats["otherHooksWaitMs"]), (3000, 0, 4000))

    def test_hook_sources_from_meta_attribute_hooks_that_let_the_tool_through(self):
        with TempRunDir("full") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(hookSources=FULL_HOOK_SOURCES))
            write_timing(run_dir, "with")

            stats = build_report.build_data(run_dir)["runs"]["with"]["stats"]

        # h1-h6 (ExitPlanMode, Write, Stop) are Kura's alone; h0 (SessionStart) is Kura's and another plugin's.
        self.assertEqual((stats["kuraWaitMs"], stats["sharedHooksWaitMs"], stats["otherHooksWaitMs"]), (6000, 1000, 0))
        self.assertEqual(stats["agentMs"], 845000 - 6000)

    def test_baseline_with_kura_loaded_but_blocked_shows_its_hook_wait(self):
        with TempRunDir("full") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(strategy="clover-toggle"))
            path = os.path.join(run_dir, "without.jsonl")
            with open(path) as stream:
                lines = stream.readlines()
            with open(path, "w") as stream:
                stream.write(json.dumps(hook_started("k", "PreToolUse:Write", plugin="clover")) + "\n")
                stream.write(json.dumps(hook_allowed("k", "PreToolUse:Write")) + "\n")
                stream.writelines(lines)
            write_timing(run_dir, "without", step_ms=150)

            stats = build_report.build_data(run_dir)["runs"]["without"]["stats"]

        self.assertEqual(stats["kuraWaitMs"], 150)
        self.assertEqual(stats["agentMs"], 398000 - 150)


FULL_HOOK_SOURCES = [
    {"source": "kura", "event": "SessionStart", "matcher": None},
    {"source": "kura", "event": "PreToolUse", "matcher": "ExitPlanMode"},
    {"source": "kura", "event": "PreToolUse", "matcher": "Edit|Write|MultiEdit"},
    {"source": "kura", "event": "Stop", "matcher": None},
    {"source": "other@x", "event": "SessionStart", "matcher": None},
    {"source": "settings:user", "event": "PostToolUse", "matcher": "Bash"},
]


class HookRegistryTest(unittest.TestCase):
    def owner(self, hook_name, kura_active=True, sources=FULL_HOOK_SOURCES):
        return build_report.registry_owner(hook_name, build_report.load_hook_sources({"hookSources": sources}), kura_active)

    def test_a_hook_only_kura_registers_is_kura(self):
        self.assertEqual(self.owner("PreToolUse:Write"), "kura")
        self.assertEqual(self.owner("PreToolUse:ExitPlanMode"), "kura")

    def test_a_hook_kura_and_another_source_register_is_shared(self):
        self.assertEqual(self.owner("SessionStart:startup"), "shared")

    def test_a_hook_kura_does_not_register_is_other(self):
        self.assertEqual(self.owner("PostToolUse:Bash"), "other")
        self.assertEqual(self.owner("PreToolUse:Bash"), "other")
        self.assertEqual(self.owner("UserPromptSubmit"), "other")

    def test_matchers_match_the_whole_tool_name(self):
        self.assertEqual(self.owner("PreToolUse:WriteNotes"), "other")
        self.assertEqual(self.owner("PreToolUse:MultiEdit"), "kura")

    def test_an_entry_without_a_matcher_or_with_star_matches_every_target(self):
        sources = [{"source": "kura", "event": "Stop", "matcher": None},
                   {"source": "kura", "event": "PostToolUse", "matcher": "*"},
                   {"source": "kura", "event": "SessionStart", "matcher": ""}]

        self.assertEqual(self.owner("Stop", sources=sources), "kura")
        self.assertEqual(self.owner("PostToolUse:Anything", sources=sources), "kura")
        self.assertEqual(self.owner("SessionStart:resume", sources=sources), "kura")

    def test_kura_entries_do_not_apply_to_a_run_without_kura(self):
        self.assertEqual(self.owner("PreToolUse:Write", kura_active=False), "other")
        self.assertEqual(self.owner("SessionStart:startup", kura_active=False), "other")

    def test_a_bad_regex_matcher_matches_only_itself(self):
        sources = [{"source": "kura", "event": "PreToolUse", "matcher": "Write("}]

        self.assertEqual(self.owner("PreToolUse:Write(", sources=sources), "kura")
        self.assertEqual(self.owner("PreToolUse:Write", sources=sources), "other")

    def test_missing_or_malformed_hook_sources_mean_none(self):
        self.assertIsNone(build_report.load_hook_sources({}))
        self.assertIsNone(build_report.load_hook_sources({"hookSources": "x"}))
        self.assertEqual(build_report.load_hook_sources({"hookSources": [{"source": 1}, "x", {"source": "kura", "event": "Stop"}]}),
                         [{"source": "kura", "event": "Stop", "matcher": None}])

    def test_hook_wait_uses_the_registry_for_hooks_the_stream_does_not_attribute(self):
        events = [hook_started("s"), hook_allowed("s", "SessionStart:startup"),
                  hook_started("w"), hook_allowed("w"),
                  hook_started("b"), hook_allowed("b", "PostToolUse:Bash"),
                  hook_started("n", plugin="other-plugin"), hook_allowed("n")]
        for event in events:
            if event["subtype"] == "hook_started":
                event["hook_name"] = next(e["hook_name"] for e in events if e.get("hook_id") == event["hook_id"]
                                          and e["subtype"] == "hook_response")
        extracted = build_report.extract_events(events)
        registry = build_report.load_hook_sources({"hookSources": FULL_HOOK_SOURCES})

        waits = build_report.hook_wait(events, list(range(8)), dict(enumerate([0, 100, 200, 1200, 1300, 1310, 1400, 1900])),
                                       extracted["hookOwners"], lambda name: build_report.registry_owner(name, registry, True))

        # SessionStart shared; Write Kura's; Bash only in settings; PreToolUse:Write named by the stream as another plugin's.
        self.assertEqual(waits, {"kuraMs": 1000, "sharedHooksMs": 100, "otherHooksMs": 510})


class OutcomeTest(unittest.TestCase):
    def run_with(self, interventions, kura_loaded=True, review=None):
        return {"interventions": interventions, "kuraLoaded": kura_loaded, "kuraReview": review}

    def test_interventions_and_requirements_are_counted(self):
        self.assertEqual(build_report.build_data(fixture("full"))["outcome"],
                         "Kura stepped in 3 times and raised 6 requirements.")

    def test_one_intervention_and_one_requirement_are_singular(self):
        self.assertEqual(build_report.outcome_summary(self.run_with([{"requirements": ["Hash tokens."]}])),
                         "Kura stepped in 1 time and raised 1 requirement.")

    def evidence(self, *messages):
        return kura_log.evidence(["[2026-12-03 18:32:04.038] [INFO] [pid=1] %s\n" % m for m in messages])

    def test_a_logged_verdict_without_intervention_means_kura_found_nothing_to_add(self):
        run = self.run_with([], review=self.evidence("verdict approved=true must=0 elapsed=1.0s session=s"))

        self.assertEqual(build_report.outcome_summary(run), "Kura reviewed the plan and found nothing to add.")

    def test_no_intervention_and_no_log_leaves_the_review_unconfirmed(self):
        summary = build_report.outcome_summary(self.run_with([]))

        self.assertNotIn("reviewed the plan", summary)
        self.assertIn("did not step in", summary)
        self.assertIn("unconfirmed", summary)

    def test_a_plan_review_that_failed_open_says_so(self):
        run = self.run_with([], review=self.evidence("should_review_plan: POST failed session=s err=timeout",
                                                     "action=exit0 reason=auth_failed session=s err=401"))

        summary = build_report.outcome_summary(run)

        self.assertNotIn("reviewed the plan", summary)
        self.assertIn("could not review the plan: the Clover backend did not answer", summary)
        self.assertIn("server_unreachable", summary)
        self.assertIn("auth_failed", summary)

    def test_a_log_with_no_review_of_the_plan_says_so(self):
        summary = build_report.outcome_summary(self.run_with([], review=self.evidence()))

        self.assertNotIn("reviewed the plan and", summary)
        self.assertIn("no review of the plan", summary)

    def test_a_write_kura_did_not_take_as_a_plan(self):
        run = self.run_with([], review=self.evidence("should_review_plan: no review needed path=/w/.try-kura/plans/p.md session=s"))

        summary = build_report.outcome_summary(run)
        self.assertIn("did not review the plan", summary)
        self.assertNotIn("reviewed the plan and", summary)

    def fixture_review(self, name):
        with open(os.path.join(HERE, "fixtures", "kura_log", name)) as log_file:
            return kura_log.evidence(log_file.readlines())

    def test_a_real_review_that_found_nothing_says_so(self):
        # The Kura run's plan got a verdict, the code two tasks, all with 0 requirements.
        summary = build_report.outcome_summary(self.run_with([], review=self.fixture_review("kura-reviewed.log")))

        self.assertIn("Kura reviewed the plan and found nothing to add.", summary)
        self.assertIn("It reviewed the code and found nothing to add.", summary)

    def test_the_enforcement_off_replies_are_not_a_review(self):
        # Same run's baseline, Kura Off: "no review needed", and a code review completed at once with no task.
        summary = build_report.outcome_summary(self.run_with([], review=self.fixture_review("baseline-enforcement-off.log")))

        self.assertIn("did not review the plan", summary)
        self.assertIn("did not review the code", summary)
        self.assertNotIn("reviewed the plan and", summary)
        self.assertNotIn("reviewed the code and", summary)

    def test_the_plan_verdict_line_says_the_same(self):
        verdict = build_report.plan_verdict(True, self.fixture_review("baseline-enforcement-off.log"), [], False)

        self.assertEqual(verdict["status"], "not_reviewed")
        self.assertIn("did not review the plan", verdict["text"])

    def test_implementation_review_that_failed_open_is_named_after_the_interventions(self):
        run = self.run_with([{"requirements": ["Hash tokens."]}], review=self.evidence(
            "verdict approved=false must=1 elapsed=1.0s session=s",
            "impl-review: action=fail_open reason=impl_server_unreachable session=s err=x"))

        summary = build_report.outcome_summary(run)

        self.assertTrue(summary.startswith("Kura stepped in 1 time and raised 1 requirement."))
        self.assertIn("could not review the code: the Clover backend did not answer (impl_server_unreachable)", summary)

    def test_implementation_review_skipped_or_off(self):
        verdict = "verdict approved=true must=0 elapsed=1.0s session=s"
        skipped = build_report.outcome_summary(self.run_with([], review=self.evidence(
            verdict, "stop-implementation-review: event=Stop session=s action=skip reason=no_session_edits")))
        off = build_report.outcome_summary(self.run_with([], review=self.evidence(
            verdict, "impl-review: feature off endpoint=/x session=s")))
        reviewed = build_report.outcome_summary(self.run_with([], review=self.evidence(
            verdict, "impl-review: completed requirements=0 polls=1 elapsed=1.0s session=s")))

        self.assertIn("did not review the code (no_session_edits)", skipped)
        self.assertIn("code review is off", off)
        self.assertIn("It reviewed the code and found nothing to add.", reviewed)

    def test_the_run_carries_the_review_evidence_from_its_kura_log(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write("[2026-12-03 18:32:04.038] [WARN] [pid=1] should_review_plan: POST failed session=s err=x\n")

            data = build_report.build_data(run_dir)

        self.assertEqual(data["runs"]["with"]["kuraReview"]["plan"]["failOpen"], ["server_unreachable"])
        self.assertIsNone(data["runs"]["without"]["kuraReview"])

    def test_a_plan_review_the_backend_did_not_answer_is_never_a_review(self):
        # The plan write failed open (backend did not answer); the code review went through.
        summary = build_report.outcome_summary(self.run_with([], review=self.fixture_review("backend-did-not-answer.log")))

        self.assertIn("Kura could not review the plan: the Clover backend did not answer (backend_unresponsive)", summary)
        self.assertNotIn("reviewed the plan", summary)
        self.assertNotIn("approved", summary)

    def test_a_failure_beside_a_verdict_is_still_no_approval(self):
        # One version failed open, a later one was approved: the run is still not a valid comparison.
        review = self.evidence("should_review_plan: POST failed session=s err=clover backend did not answer (skipped)",
                               "verdict approved=true must=0 elapsed=1.0s session=s")

        summary = build_report.outcome_summary(self.run_with([], review=review))
        verdict = build_report.plan_verdict(True, review, [], False)

        for text in (summary, verdict["text"]):
            self.assertIn("could not review", text)
            self.assertNotIn("found nothing", text)
            self.assertNotIn("approved", text)
        self.assertEqual(verdict["status"], "failed_open")

    def test_a_code_review_that_failed_open_never_says_nothing_found(self):
        review = self.evidence("verdict approved=true must=0 elapsed=1.0s session=s",
                               "impl-review: action=fail_open reason=impl_server_unreachable session=s err=x",
                               "impl-review: completed requirements=0 polls=1 elapsed=1.0s session=s")

        summary = build_report.outcome_summary(self.run_with([], review=review))

        self.assertIn("It could not review the code: the Clover backend did not answer (impl_server_unreachable).",
                      summary)
        self.assertNotIn("reviewed the code", summary)

    def test_the_failed_steps_reach_the_report_data(self):
        with TempRunDir("full") as run_dir:
            shutil.copy(os.path.join(HERE, "fixtures", "kura_log", "backend-did-not-answer.log"),
                        os.path.join(run_dir, "with.kura.log"))
            data = build_report.build_data(run_dir)

        self.assertEqual(data["kuraFailedOpen"], [{"step": "plan", "reasons": ["backend_unresponsive"],
                                                   "backendDown": True}])
        self.assertEqual(build_report.build_data(fixture("full"))["kuraFailedOpen"], [])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_says_the_comparison_is_not_valid(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for failed in (False, True):
            with TempRunDir("full") as run_dir:
                if failed:
                    shutil.copy(os.path.join(HERE, "fixtures", "kura_log", "backend-did-not-answer.log"),
                                os.path.join(run_dir, "with.kura.log"))
                data = build_report.build_data(run_dir)
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            text = result.stdout.decode()
            with self.subTest(failed=failed):
                if failed:
                    self.assertIn("Kura could not review: the Clover backend did not answer. "
                                  "This comparison is not valid; rerun the Kura run.", text)
                    self.assertIn("Plan review: backend_unresponsive", text)
                else:
                    self.assertNotIn("Kura could not review", text)

    def test_kura_not_loaded_did_not_review(self):
        self.assertEqual(build_report.outcome_summary(self.run_with([], kura_loaded=False)),
                         "Kura was not loaded in the run with Kura, so it did not review anything.")


class PageLayoutTest(unittest.TestCase):
    def setUp(self):
        html = build_report.render(build_report.build_data(fixture("full")))
        self.script = re.search(r'<script id="app">(.*?)</script>', html, re.S).group(1)

    def test_security_outcome_comes_first(self):
        order = [self.script.index(marker) for marker in (
            "data.outcome", 'section("What Kura caught"', 'section("Plan"', 'section("Code"')]

        self.assertEqual(order, sorted(order))

    def test_page_has_no_waiting_for_kura_wording(self):
        self.assertNotIn("waiting for Kura", self.script)


# The page's script in node against a minimal DOM (root holds the page): prefix a test's own query to it.
DOM_JS = r"""
const html = require("fs").readFileSync(0, "utf8");
const dataText = html.match(/<script type="application\/json" id="data">([\s\S]*?)<\/script>/)[1];
const app = html.match(/<script id="app">([\s\S]*?)<\/script>/)[1];
function Node(tag) { this.tag = tag; this.attrs = {}; this.children = []; }
Node.prototype.appendChild = function (c) { this.children.push(c); return c; };
Node.prototype.removeChild = function (c) { this.children.splice(this.children.indexOf(c), 1); return c; };
Object.defineProperty(Node.prototype, "firstChild", { get() { return this.children[0] || null; } });
Node.prototype.setAttribute = function (k, v) { this.attrs[k] = v; };
Node.prototype.addEventListener = function () {};
Object.defineProperty(Node.prototype, "textContent", {
  get() { return this.children.map(c => c.tag ? c.textContent : c.text).join(""); } });
const root = new Node("div");
global.document = { createElement: t => new Node(t), createTextNode: t => ({ text: String(t) }),
  getElementById: id => id === "data" ? { textContent: dataText } : root, title: "" };
new Function(app)();
"""


PLAN_PATH = "/wt/with/.try-kura/plans/plan.md"
KURA_DENY_STDOUT = json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "Security requirements to address:\n\t[1] Hash reset tokens before storing them.\n"}})


def interactive_entries(session="sess-with"):
    """An interactive Claude Code session transcript (~/.claude/projects/<dir>/<id>.jsonl), as entries."""
    base = {"sessionId": session, "cwd": "/wt/with", "isSidechain": False}

    def entry(kind, at, **fields):
        item = dict(base, type=kind, timestamp="2026-12-02T10:%s:00.000Z" % at, uuid="u-" + at)
        item.update(fields)
        return item

    def assistant(at, message_id, content, usage):
        return entry("assistant", at, message={"id": message_id, "role": "assistant", "model": "claude-opus-5-5",
                                                "content": content, "usage": usage})

    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200, "output_tokens": 50}
    return [
        {"type": "mode", "mode": "acceptEdits", "sessionId": session},
        entry("user", "00", message={"role": "user", "content": "# Task: reset\n\nbuild it"}, origin={"kind": "human"}),
        entry("attachment", "00", attachment={"type": "hook_success", "hookName": "SessionStart", "hookEvent": "SessionStart",
                                              "stdout": "", "stderr": "", "exitCode": 0,
                                              "command": 'bash "${CLAUDE_PLUGIN_ROOT}/claude/scripts/run-hook.sh" session-baseline'}),
        assistant("01", "m1", [{"type": "tool_use", "id": "t1", "name": "Write",
                                "input": {"file_path": PLAN_PATH, "content": "# Plan\n\n1. Add the endpoint.\n"}}], usage),
        entry("attachment", "02", attachment={"type": "hook_success", "hookName": "PreToolUse:Write", "hookEvent": "PreToolUse",
                                              "toolUseID": "t1", "stdout": KURA_DENY_STDOUT, "stderr": "", "exitCode": 0,
                                              "command": 'bash "${CLAUDE_PLUGIN_ROOT}/claude/scripts/run-hook.sh" review-plan-write'}),
        entry("user", "02", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                                                                  "content": "PreToolUse:Write hook error: Security requirements"}]}),
        entry("user", "03", message={"role": "user", "content": "please also add a test"}, origin={"kind": "human"}),
        entry("user", "03", isMeta=True, message={"role": "user", "content": "<system-reminder>meta</system-reminder>"}),
        assistant("04", "m2", [{"type": "tool_use", "id": "t2", "name": "Write",
                                "input": {"file_path": PLAN_PATH, "content": "# Plan\n\n1. Hash tokens.\n2. Add the endpoint.\n"}}], usage),
        entry("user", "04", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}),
        assistant("05", "m3", [{"type": "text", "text": "Done."}], usage),
        {"type": "cost-state", "sessionId": session, "totalCostUSD": 1.25, "totalDuration": 999999999,
         "modelUsage": {"claude-opus-5-5": {"inputTokens": 30, "outputTokens": 150, "cacheReadInputTokens": 3000,
                                            "cacheCreationInputTokens": 600, "costUSD": 1.25}}},
    ]


class InteractiveRunTest(unittest.TestCase):
    def build(self, entries=None):
        with TempRunDir("full") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(interactive=True))
            with open(os.path.join(run_dir, "with.jsonl"), "w") as stream:
                for entry in entries or interactive_entries():
                    stream.write(json.dumps(entry) + "\n")
            return build_report.build_data(run_dir)

    def test_events_convert_to_the_stream_shape(self):
        events, user_messages = build_report.interactive_events(interactive_entries())

        self.assertEqual(events[0], {"type": "system", "subtype": "init", "session_id": "sess-with"})
        responses = [event for event in events if event.get("subtype") == "hook_response"]
        self.assertEqual([event["hook_name"] for event in responses], ["SessionStart", "PreToolUse:Write"])
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(events[-1]["total_cost_usd"], 1.25)
        self.assertEqual(events[-1]["duration_ms"], 5 * 60 * 1000)
        self.assertEqual(events[-1]["num_turns"], 3)
        self.assertEqual(user_messages, [{"text": "please also add a test", "at": "2026-12-02T10:03:00.000Z"}])

    def test_the_report_reads_plans_interventions_and_cost_from_an_interactive_session(self):
        data = self.build()
        run = data["runs"]["with"]

        self.assertTrue(data["interactive"])
        self.assertEqual([plan["outcome"] for plan in run["plans"]], ["denied_by_kura", "accepted"])
        self.assertEqual(len(run["interventions"]), 1)
        self.assertEqual(run["interventions"][0]["requirements"], ["Hash reset tokens before storing them."])
        self.assertEqual(run["stats"]["costUsd"], 1.25)
        self.assertEqual(run["stats"]["durationMs"], 5 * 60 * 1000)
        self.assertEqual(run["userMessages"], [{"text": "please also add a test", "at": "2026-12-02T10:03:00.000Z"}])

    def test_an_interactive_run_has_no_measured_hook_wait(self):
        # The session's lines were never timed (its timing file stays empty): the wait is unknown, not zero.
        with TempRunDir("full") as run_dir:
            edit_meta(run_dir, lambda meta: meta.update(interactive=True))
            with open(os.path.join(run_dir, "with.jsonl"), "w") as stream:
                for entry in interactive_entries():
                    stream.write(json.dumps(entry) + "\n")
            open(os.path.join(run_dir, "with.timing.tsv"), "w").close()
            stats = build_report.build_data(run_dir)["runs"]["with"]["stats"]

        self.assertIsNone(stats["kuraWaitMs"])
        self.assertIsNone(stats["agentMs"])

    def test_a_headless_run_is_not_interactive_and_has_no_user_messages(self):
        data = build_report.build_data(fixture("full"))

        self.assertFalse(data["interactive"])
        self.assertEqual(data["runs"]["with"]["userMessages"], [])

    def test_sidechain_entries_are_left_out(self):
        entries = interactive_entries()
        entries.insert(3, dict(entries[1], isSidechain=True, message={"role": "user", "content": "subagent prompt"}))

        _, user_messages = build_report.interactive_events(entries)

        self.assertNotIn("subagent prompt", [message["text"] for message in user_messages])

    def test_the_page_says_time_and_cost_include_the_interaction_and_shows_user_messages(self):
        html = build_report.render(self.build())
        script = re.search(r'<script id="app">(.*?)</script>', html, re.S).group(1)

        self.assertIn("data.interactive", script)
        self.assertIn("userMessages", script)

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_rendered_page_marks_the_interactive_run_and_lists_user_messages(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        result = subprocess.run(["node", "-e", page_js], input=build_report.render(self.build()).encode("utf-8"),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        text = result.stdout.decode()

        self.assertIn("Each run was a session the user drove.", text)
        self.assertNotIn("time and cost", text)
        self.assertIn("please also add a test", text)
        self.assertNotIn("Kura reviewed this run and found nothing to add", text)


class BaseCommitTest(unittest.TestCase):
    """The base both runs started from: its ref, and a warning when it has commits no remote has."""

    def build(self, **repo):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "meta.json")
            with open(path) as meta_file:
                meta = json.load(meta_file)
            meta["repo"].update(repo)
            with open(path, "w") as meta_file:
                json.dump(meta, meta_file)
            return build_report.build_data(run_dir)

    def test_the_base_ref_and_whether_it_is_pushed_are_kept(self):
        data = self.build(baseRef="origin/HEAD", baseUnpushed=False)

        self.assertEqual(data["repo"]["baseRef"], "origin/HEAD")
        self.assertFalse(data["repo"]["baseUnpushed"])

    def test_an_older_meta_has_no_base_ref(self):
        data = build_report.build_data(fixture("full"))

        self.assertIsNone(data["repo"]["baseRef"])
        self.assertFalse(data["repo"]["baseUnpushed"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_names_the_base_and_warns_about_unpushed_commits(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for unpushed in (False, True):
            result = subprocess.run(["node", "-e", page_js],
                                    input=build_report.render(self.build(baseRef="HEAD", baseUnpushed=unpushed)).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            text = result.stdout.decode()

            self.assertIn("same starting code (3f9c2a1)", text)
            if unpushed:
                self.assertIn("not on any remote", text)
            else:
                self.assertNotIn("not on any remote", text)


    def test_whether_kura_had_its_code_review_base_is_kept(self):
        self.assertFalse(self.build(originHead=False)["repo"]["originHead"])
        self.assertTrue(self.build(originHead=True)["repo"]["originHead"])
        self.assertIsNone(build_report.build_data(fixture("full"))["repo"]["originHead"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_warns_when_kura_had_no_base_for_its_code_review(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for origin_head in (True, False, None):
            result = subprocess.run(["node", "-e", page_js],
                                    input=build_report.render(self.build(originHead=origin_head)).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with self.subTest(origin_head=origin_head):
                if origin_head is False:
                    self.assertIn("No origin/HEAD:", result.stdout.decode())
                else:
                    self.assertNotIn("No origin/HEAD:", result.stdout.decode())


class RepoRulesTest(unittest.TestCase):
    """run-pair.sh hides the repository's agent rule files in both runs; older run dirs did not."""

    def build(self, **meta_update):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "meta.json")
            with open(path) as meta_file:
                meta = json.load(meta_file)
            meta.update(meta_update)
            with open(path, "w") as meta_file:
                json.dump(meta, meta_file)
            return build_report.build_data(run_dir)

    def test_hidden_rules_are_kept(self):
        self.assertEqual(self.build(repoRules="hidden")["repoRules"], "hidden")

    def test_an_older_meta_kept_the_rules(self):
        self.assertIsNone(build_report.build_data(fixture("full"))["repoRules"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_says_the_rule_files_were_hidden(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for hidden in (False, True):
            data = self.build(repoRules="hidden") if hidden else self.build()
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            text = result.stdout.decode()

            if hidden:
                self.assertIn("Project rule files were hidden in both.", text)
            else:
                self.assertNotIn("rule files were hidden", text)

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_says_tests_were_not_run(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        self.assertIs(self.build(noTests=True)["noTests"], True)
        self.assertIs(build_report.build_data(fixture("full"))["noTests"], False)  # older run dirs: off
        for no_tests in (False, True):
            data = self.build(noTests=True) if no_tests else self.build()
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with self.subTest(no_tests=no_tests):
                if no_tests:
                    self.assertIn("Both runs were told not to run tests (--no-tests).", result.stdout.decode())
                else:
                    self.assertNotIn("told not to run tests", result.stdout.decode())

    def test_hidden_user_memory_is_kept(self):
        self.assertEqual(self.build(userMemory="hidden")["userMemory"], "hidden")
        self.assertIsNone(build_report.build_data(fixture("full"))["userMemory"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_says_the_user_memory_was_hidden(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for hidden in (False, True):
            data = self.build(userMemory="hidden" if hidden else "kept")
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with self.subTest(hidden=hidden):
                if hidden:
                    self.assertIn("Your own CLAUDE.md was hidden in both.", result.stdout.decode())
                else:
                    self.assertNotIn("Your own CLAUDE.md was hidden", result.stdout.decode())


class KuraKnewTest(unittest.TestCase):
    """prepare --context-target: the Clover context item the task targets, kept out of both runs' prompts."""

    TARGET = {"item": "Only building managers may issue guest passes for a building", "source": "Security review "
              "'Guest passes' (2026-10), requirement REQ-12", "priority": "High",
              "why": "The task adds pass creation for front desks; the code has no manager check to copy."}

    def build(self, target):
        with TempRunDir("full") as run_dir:
            if target is not None:
                os.makedirs(os.path.join(run_dir, ".runner"), exist_ok=True)
                with open(os.path.join(run_dir, ".runner", "kura-target.json"), "w") as out:
                    out.write(target if isinstance(target, str) else json.dumps(target))
            return build_report.build_data(run_dir)

    def test_the_target_reaches_the_report(self):
        self.assertEqual(self.build(self.TARGET)["kuraKnew"], self.TARGET)

    def test_no_target_or_a_bad_one_is_none(self):
        for target in (None, "not json", json.dumps(["a"]), json.dumps({"item": "", "source": "x"}),
                       json.dumps({"item": "x"})):
            with self.subTest(target=target):
                self.assertIsNone(self.build(target)["kuraKnew"])

    def test_extra_or_odd_fields_are_dropped(self):
        knew = self.build(dict(self.TARGET, priority=3, secret="x"))["kuraKnew"]

        self.assertEqual(sorted(knew), ["item", "priority", "source", "why"])
        self.assertIsNone(knew["priority"])

    def meta_build(self, **task):
        with TempRunDir("full") as run_dir:
            path = os.path.join(run_dir, "meta.json")
            with open(path) as meta_file:
                meta = json.load(meta_file)
            meta["task"].update(task)
            with open(path, "w") as meta_file:
                json.dump(meta, meta_file)
            return build_report.build_data(run_dir)

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_has_no_context_run_banner(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for flag in (False, True, None):
            data = self.meta_build(source="jira", key="SHOP-142", contextTarget=flag)
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            with self.subTest(flag=flag):
                self.assertNotIn("contextTarget", data["task"])
                self.assertNotIn("Not a context run", result.stdout.decode())
                self.assertNotIn("not picked from your Clover context", result.stdout.decode())

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_page_shows_what_kura_knew(self):
        page_js = DOM_JS + "console.log(root.textContent);"
        for target in (None, self.TARGET):
            data = self.build(target)
            result = subprocess.run(["node", "-e", page_js], input=build_report.render(data).encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            text = result.stdout.decode()
            with self.subTest(target=bool(target)):
                if target:
                    self.assertIn("Kura knew (High): Only building managers may issue guest passes for a building", text)
                    self.assertIn("From Clover: Security review 'Guest passes' (2026-10), requirement REQ-12", text)
                    self.assertIn("Why this task: The task adds pass creation", text)
                else:
                    self.assertNotIn("Kura knew", text)


CONSIDERED = os.path.join(HERE, "fixtures", "kura_considered")


PAGE_JS = DOM_JS + r"""
function find(node, test) {
  if (!node.tag) { return []; }
  return (test(node) ? [node] : []).concat(...node.children.map(c => find(c, test)));
}
const cls = (n, name) => (" " + (n.attrs["class"] || "") + " ").indexOf(" " + name + " ") >= 0;
const sections = find(root, n => n.tag === "section");
const titled = t => sections.find(s => find(s, n => n.tag === "h2" && n.textContent === t).length);
const changed = titled("What Kura changed");
const did = titled("What Kura did");
const runsCard = sections.find(s => cls(s, "runs"));
const metricsOf = card => card ? find(card, n => cls(n, "metric") && !cls(n, "count")).map(m => [find(m, n => n.tag === "dt")[0].textContent].concat(
    find(m, n => cls(n, "val")).map(v => v.attrs["class"] + "|" + find(v, n => cls(n, "who"))[0].textContent + "|" +
      find(v, n => cls(n, "num"))[0].textContent), find(m, n => cls(n, "delta")).map(d => "delta|" + d.textContent))) : null;
const runDetails = find(root, n => n.tag === "details" && cls(n, "fold") && f0(n) === "Run details")[0];
console.log(JSON.stringify({
  text: root.textContent,
  runDetails: runDetails ? runDetails.textContent : "",
  runs: metricsOf(runsCard),
  counts: runsCard ? find(runsCard, n => cls(n, "count")).map(m => [find(m, n => n.tag === "dt")[0].textContent,
    find(m, n => cls(n, "num"))[0].textContent].concat(find(m, n => cls(n, "delta")).map(d => d.textContent))) : null,
  runsIndex: sections.indexOf(runsCard),
  runsFolded: !!runsCard && find(root, n => n.tag === "details" && find(n, m => m === runsCard).length).length > 0,
  items: changed ? find(changed, n => cls(n, "req-row") && cls(n, "required")).map(it => ({
    title: find(it, n => cls(n, "req-line"))[0].textContent,
    sides: find(it, n => cls(n, "side")).map(sd => ({cls: sd.attrs["class"], h: find(sd, n => n.tag === "h4")[0].textContent,
      points: find(sd, n => n.tag === "li").map(li => li.textContent),
      files: find(sd, n => cls(n, "file")).map(f => [f.textContent, f.attrs.title || ""]), text: sd.textContent}))})) : null,
  changedText: changed ? changed.textContent : null,
  stages: changed ? find(changed, n => cls(n, "stage-head")).map(h => h.textContent) : [],
  planQuiet: changed ? find(changed, n => cls(n, "plan-stage")).flatMap(st => find(st, n => cls(n, "quiet")).map(q => q.textContent)) : [],
  riskCards: changed ? find(changed, n => cls(n, "risk-item")).map(it => ({
    wide: cls(it, "wide"), chips: (find(it, n => cls(n, "code-chips"))[0] || {children: []}).children.map(ch => ch.textContent),
    title: find(it, n => cls(n, "code-title"))[0].textContent,
    plain: (find(it, n => n.tag === "p" && !cls(n, "honest"))[0] || {textContent: null}).textContent,
    rows: find(it, n => cls(n, "req-line")).map(l => l.textContent)})) : [],
  codeQuiet: changed ? find(changed, n => cls(n, "code-stage")).flatMap(st => find(st, n => cls(n, "quiet")).map(q => q.textContent)) : [],
  suggestionsId: (find(root, n => n.tag === "details" && n.attrs.id === "suggestions")[0] || {children: [{textContent: ""}]}).children[0].textContent,
  codeCards: (() => { const c = changed && find(changed, n => cls(n, "code-stage"))[0];
    return c && find(c, n => cls(n, "code-item")).length ? find(c, n => cls(n, "code-item")).map(it => ({
      chips: find(it, n => cls(n, "chip")).map(ch => [ch.attrs["class"], ch.textContent]),
      title: find(it, n => cls(n, "code-title"))[0].textContent, text: it.textContent,
      files: find(it, n => cls(n, "file")).map(f => f.textContent)})) : null; })(),
  sectionOrder: sections.map(s => (find(s, n => n.tag === "h2")[0] || {textContent: ""}).textContent),
  steps: did ? find(did, n => n.tag === "li").map(li => li.textContent) : [],
  folds: find(root, n => n.tag === "details" && cls(n, "fold")).map(f => f.children[0].textContent),
  suggested: (() => { const f = find(root, n => n.tag === "details" && cls(n, "fold") && /^Kura also suggested/.test(f0(n)))[0];
    return f ? find(f, n => n.tag === "li").map(li => li.textContent) : []; })()}));
function f0(n) { return n.children[0] && n.children[0].textContent || ""; }
"""


def render_page(data):
    result = subprocess.run(["node", "-e", PAGE_JS], input=build_report.render(data).encode("utf-8"),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if result.returncode:
        raise AssertionError(result.stderr.decode())
    return json.loads(result.stdout.decode())


def requirement_row(name, classification="Optional", priority="Medium", status="Pending", text=None):
    return {"name": name, "classification": classification, "priority": priority, "status": status,
            "requirement": text or name + " in full.", "explanation": "x", "source_threats": []}


def considered_session(*requirements, implementation=()):
    return {"status": "Found", "implementation": list(implementation),
            "plans": [{"intervention_mode": "AnyTask", "requirements": list(requirements)}]}


def judged(name, without, with_, title=None, points=None):
    return {"requirement": name, "title": title or name + " title", "plain": name + " plain.",
            "without": {"handled": without, "plain": name + " without.", "evidence": (points or {}).get("without", [])},
            "with": {"handled": with_, "plain": name + " with.", "evidence": (points or {}).get("with", [])}}


class KuraConsideredTest(unittest.TestCase):
    """The requirements Clover's reviews raised in both runs' sessions (list_coding_session_requirements)."""

    def build(self, files=("without.json", "with.json", "outcomes.json"), extra=None, full=False):
        names = {"without.json": "kura-considered.without.json", "with.json": "kura-considered.with.json",
                 "outcomes.json": "outcomes.json"}
        with TempRunDir("full") as run_dir:
            for name in files:
                shutil.copy(os.path.join(CONSIDERED, name), os.path.join(run_dir, names[name]))
            for name, content in (extra or {}).items():
                with open(os.path.join(run_dir, name), "w") as out:
                    if isinstance(content, str):
                        out.write(content)
                    else:
                        json.dump(content, out)
            data = build_report.build_data(run_dir)
        return data if full else data["kuraConsidered"]

    def test_no_requirement_data_leaves_the_section_out(self):
        self.assertIsNone(self.build(files=()))
        self.assertIsNone(self.build(files=(), extra={"kura-considered.with.json": ["not", "a", "session"]}))
        for bad in ({}, {"status": "SessionNotFound"}, {"status": "SessionNotFound", "plans": []}):
            self.assertIsNone(self.build(files=(), extra={"kura-considered.with.json": bad}), bad)

    def test_a_failed_fetch_shows_one_grey_line_and_the_rest_of_the_report(self):
        data = self.build(files=(), full=True, extra={
            "kura-considered.skipped.json": {"reason": "python3 does not trust Clover's certificate"}})
        self.assertIsNone(data["kuraConsidered"])
        self.assertEqual(data["kuraConsideredSkipped"], "python3 does not trust Clover's certificate")
        page = render_page(data)
        self.assertIn("Kura\u2019s review details could not be loaded (python3 does not trust Clover's certificate).",
                      page["text"])
        self.assertEqual([m[0] for m in page["runs"]], ["Result"])

        # Fetched rows win over an older failure; a missing or unreadable reason file adds no line.
        fetched = self.build(full=True, extra={"kura-considered.skipped.json": {"reason": "an older failure"}})
        self.assertIsNotNone(fetched["kuraConsidered"])
        self.assertNotIn("could not be loaded", render_page(fetched)["text"])
        for bad in (None, "not json", {"reason": 3}, ["reason"]):
            extra = {} if bad is None else {"kura-considered.skipped.json": bad}
            data = self.build(files=(), full=True, extra=extra)
            self.assertIsNone(data["kuraConsideredSkipped"], bad)
            self.assertNotIn("could not be loaded", render_page(data)["text"])

    def test_rows_saved_for_another_session_are_ignored(self):
        with TempRunDir("full") as run_dir:
            for name, target in (("without.json", "kura-considered.without.json"), ("with.json", "kura-considered.with.json")):
                shutil.copy(os.path.join(CONSIDERED, name), os.path.join(run_dir, target))
            meta_path = os.path.join(run_dir, "meta.json")
            with open(meta_path) as meta_file:
                meta = json.load(meta_file)
            meta["runs"]["with"]["sessionId"] = "a-newer-session"
            meta["runs"]["without"]["sessionId"] = "204bb187-6a12-4bf2-82bc-9549bc4bab62"
            with open(meta_path, "w") as meta_file:
                json.dump(meta, meta_file)
            items = build_report.build_data(run_dir)["kuraConsidered"]["items"]
        self.assertFalse(any(item["raisedWith"] for item in items))
        self.assertTrue(any(item["raisedWithout"] for item in items))

    def test_the_items_of_a_run(self):
        # The area restriction was Must in the baseline's review, Optional in the Kura run's.
        items = self.build()["items"]
        self.assertEqual([item["name"] for item in items], [
            "Restrict guest pass area assignment to host permissions", "Bound pass lifetime and privileges",
            "Bounded expiry enforcement", "Shared rate limiting for visitor guest pass creation"])
        role = items[0]
        self.assertEqual((role["type"], role["risk"], role["group"]), ("Required", "High", "changed"))
        self.assertTrue(role["raisedWith"] and role["raisedWithout"])
        self.assertTrue(role["threat"]["title"].startswith("Area access elevation via arbitrary area assignment"))
        # The old string form of evidence reads as a point with no file.
        self.assertEqual(role["outcomes"]["without"]["evidence"], [
            {"plain": "resolveAreas checks only that each requested area exists", "file": None, "line": None}])
        self.assertEqual({item["type"] for item in items[1:]}, {"Suggested"})
        self.assertEqual({item["group"] for item in items[1:]}, {"other"})  # not judged yet

    def test_a_baseline_cut_off_by_its_limit_is_never_shown_as_missing_a_fix(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "meta.json")) as source:
                meta = json.load(source)
        meta["runs"]["without"]["timedOut"] = True
        gap, kept = "Check account ownership", "Rate limit exports"
        data = self.build(files=(), full=True, extra={
            "meta.json": meta,
            "kura-considered.with.json": considered_session(requirement_row(gap, "Must", "High"),
                                                            requirement_row(kept, "Must", "High")),
            "kura-considered.without.json": considered_session(requirement_row("Encrypt stored secrets")),
            "outcomes.json": {"requirements": [judged(gap, False, True), judged(kept, True, True),
                                               judged("Encrypt stored secrets", False, True)]}})
        items = {item["name"]: item for item in data["kuraConsidered"]["items"]}
        self.assertEqual({item["group"] for item in items.values()}, {"other"})
        self.assertIsNone(items[gap]["outcomes"]["without"]["handled"])
        self.assertTrue(items[kept]["outcomes"]["without"]["handled"])  # what it did write still counts
        page = render_page(data)
        self.assertIn("The run without Kura did not finish: it hit its time limit. "
                      "Something missing from its code may only be unfinished.", page["text"])
        shown = {item["title"]: item for item in page["items"]}
        cut = next(item for title, item in shown.items() if gap in title)
        self.assertEqual(cut["sides"][0]["h"], "Without Kura \u00b7 did not finish")
        self.assertNotIn("without.", cut["sides"][0]["text"])
        for claim in ("Fixed after Kura asked", "not done", "The run without Kura did not do this"):
            self.assertNotIn(claim, page["text"])

    def test_a_cut_off_baseline_without_its_stream_is_still_cut_off(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "meta.json")) as source:
                meta = json.load(source)
            meta["runs"]["without"]["timedOut"] = True
            for name, content in (("meta.json", meta), ("outcomes.json", {"requirements": [judged("Check it", False, True)]}),
                                  ("kura-considered.with.json", considered_session(requirement_row("Check it", "Must", "High")))):
                with open(os.path.join(run_dir, name), "w") as out:
                    json.dump(content, out)
            os.remove(os.path.join(run_dir, "without.jsonl"))
            data = build_report.build_data(run_dir)
        self.assertEqual(data["runs"]["without"]["status"], "missing")
        self.assertIsNone(data["kuraConsidered"]["items"][0]["outcomes"]["without"]["handled"])
        # Metadata that is not an object for the baseline still builds a report.
        meta["runs"]["without"] = "broken"
        self.assertIsNotNone(self.build(full=True, extra={"meta.json": meta})["kuraConsidered"])

    def test_the_item_split(self):
        # changed: raised in the Kura run, done only there. bonus: raised only by the baseline's watch-only review,
        # done only in the Kura run. notDone: done in neither. other: done in both, or not judged.
        items = self.build(files=(), extra={
            "kura-considered.with.json": considered_session(requirement_row("Check account ownership", "Must", "High"),
                                                             requirement_row("Rate limit exports")),
            "kura-considered.without.json": considered_session(requirement_row("Encrypt stored secrets"),
                                                                requirement_row("Audit pass creation"),
                                                                requirement_row("Log failed logins"), requirement_row("Rotate signing keys")),
            "outcomes.json": {"requirements": [
                judged("Check account ownership", False, True), judged("Rate limit exports", False, False),
                judged("Encrypt stored secrets", False, True), judged("Audit pass creation", True, True),
                judged("Rotate signing keys", True, False)]}})["items"]
        self.assertEqual({item["name"]: item["group"] for item in items}, {
            "Check account ownership": "changed", "Rate limit exports": "notDone", "Encrypt stored secrets": "bonus",
            "Audit pass creation": "other", "Log failed logins": "other", "Rotate signing keys": "baselineOnly"})

    def test_required_first_then_risk_then_name(self):
        rows = [requirement_row("Rate limit exports", priority="High"), requirement_row("Audit pass creation", priority="High"),
                requirement_row("Encrypt stored secrets", priority="Critical"),
                requirement_row("Validate upload size", "Must", "Medium"), requirement_row("Check account ownership", "Must", "High"),
                requirement_row("Log failed logins", priority="Low")]
        items = self.build(files=(), extra={"kura-considered.with.json": considered_session(*rows)})["items"]
        self.assertEqual([i["name"] for i in items], ["Check account ownership", "Validate upload size", "Encrypt stored secrets",
                                                      "Audit pass creation", "Rate limit exports", "Log failed logins"])
        self.assertEqual([(i["type"], i["risk"]) for i in items[:3]],
                         [("Required", "High"), ("Required", "Medium"), ("Suggested", "Critical")])

    def test_an_outcome_named_by_its_requirement_text_matches_and_duplicates_merge(self):
        text = "Refuse areas the host cannot enter."
        entry = judged(text.upper(), False, True, title="Passes open only your areas")
        items = self.build(files=(), extra={
            "kura-considered.with.json": considered_session(requirement_row("Restrict areas", "Must", text=text)),
            "outcomes.json": {"requirements": [{"requirement": text, "title": "Passes open only your areas"},
                                               dict(entry, title=None)]}})["items"]
        self.assertEqual(items[0]["title"], "Passes open only your areas")
        self.assertIs(items[0]["outcomes"]["with"]["handled"], True)
        self.assertEqual(items[0]["group"], "changed")

    def pending(self, files, extra=None):
        names = {"without.json": "kura-considered.without.json", "with.json": "kura-considered.with.json",
                 "outcomes.json": "outcomes.json"}
        with TempRunDir("full") as run_dir:
            for name in files:
                shutil.copy(os.path.join(CONSIDERED, name), os.path.join(run_dir, names[name]))
            for name, content in (extra or {}).items():
                with open(os.path.join(run_dir, name), "w") as out:
                    json.dump(content, out)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(build_report.main([run_dir]), 0)
            return build_report.pending_outcomes(build_report.build_data(run_dir)), out.getvalue()

    NAMES = ["Restrict guest pass area assignment to host permissions", "Bound pass lifetime and privileges",
             "Bounded expiry enforcement", "Shared rate limiting for visitor guest pass creation"]

    def test_pending_outcomes_counts_items_without_a_plain_title_or_a_required_items_judgments(self):
        count, printed = self.pending(("without.json", "with.json"))
        self.assertEqual(count, 4)
        self.assertIn("outcomes pending: 4", printed)
        self.assertEqual(self.pending(("without.json", "with.json", "outcomes.json"))[0], 4)  # no plain text yet
        all_judged = {"verdict": {"without": "Any pass opens any area.", "with": "Passes open only your areas."},
                      "requirements": [judged(name, False, False) for name in self.NAMES]}
        count, printed = self.pending(("without.json", "with.json"), {"outcomes.json": all_judged})
        self.assertEqual(count, 0)
        self.assertNotIn("outcomes pending", printed)
        unjudged = {"requirements": [{k: v for k, v in judged(name, False, False).items() if k != "with"}
                                     for name in self.NAMES]}
        # Only the Required or High ones need both sides judged.
        self.assertEqual(self.pending(("without.json", "with.json"), {"outcomes.json": unjudged})[0], 2)
        self.assertEqual(self.pending(())[0], 0)
        self.assertEqual(self.pending((), {"kura-considered.with.json": {"status": "Found", "plans": []}})[0], 0)

    def test_checked_counts_the_kura_runs_distinct_requirements_and_bare_threats(self):
        considered = self.build(files=(), extra={
            "kura-considered.without.json": considered_session(requirement_row("Rate limit"), requirement_row("Audit log")),
            "kura-considered.with.json": considered_session(requirement_row("Rate limit"), requirement_row("CORS", text="Allow only known sites."), implementation=[
                {"title": "u", "severity": 2, "requirements": [  # repeats a plan requirement: counted once
                    {"requirement": "allow only known sites.", "status": "Open", "evidence": []}]},
                {"title": "t", "severity": 2, "requirements": [
                    {"requirement": "Log the revocation.", "status": "Open", "evidence": []},
                    {"requirement": "log the revocation.", "status": "Open", "evidence": []}]}])})
        self.assertEqual(considered["checked"], 3)  # the Kura run's: Rate limit, CORS, one code item (not Audit log)
        considered = self.build(files=(), extra={
            "kura-considered.without.json": considered_session(requirement_row("MFA")),
            "kura-considered.with.json": considered_session(requirement_row("mfa"), implementation=[
                {"title": "Session hijack", "severity": 5, "requirements": []}])})
        self.assertEqual(considered["checked"], 2)
        self.assertEqual(len(considered["items"]), 1)
        self.assertTrue(considered["mayBeHighRisk"])

    def test_unknown_risk_or_a_missing_kura_result_gives_no_reassurance(self):
        for extra in ({"kura-considered.with.json": considered_session(requirement_row("A", priority=None))},
                      {"kura-considered.with.json": considered_session(requirement_row("A"), implementation=[
                          {"title": "t", "severity": None, "requirements": []}])}):
            self.assertTrue(self.build(files=(), extra=extra)["mayBeHighRisk"])
        self.assertFalse(self.build(files=(), extra={
            "kura-considered.with.json": considered_session(requirement_row("A"))})["mayBeHighRisk"])
        self.assertIsNone(self.build(files=(), extra={"kura-considered.without.json": {"status": "Found", "plans": []}}))
        empty = self.build(files=(), extra={"kura-considered.with.json": {"status": "Found", "plans": []}})
        self.assertEqual((empty["checked"], empty["items"]), (0, []))

    def kura_reviewed(self, log):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.with.json"), "w") as out:
                json.dump({"status": "Found", "plans": []}, out)
            if log is not None:
                with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                    log_file.write(log)
            return build_report.build_data(run_dir)["kuraConsidered"]["kuraReviewed"]

    def test_kura_reviewed_only_after_a_clean_finished_review(self):
        line = "[2026-12-08 12:01:00.000] [INFO] [pid=2] %s\n"
        approved = PlanSectionTest.verdict(True, 0)
        self.assertFalse(self.kura_reviewed(None))  # the fixture's log confirms no review
        for log in (approved + line % "impl-review: action=fail_open reason=backend_unresponsive session=s",
                    approved + line % "impl-review: pending task=t1 session=s",
                    PlanSectionTest.verdict(False, 1) + approved,
                    approved + line % "impl-review: completed requirements=1 polls=1 session=s"):
            with self.subTest(log=log):
                self.assertFalse(self.kura_reviewed(log))
        self.assertTrue(self.kura_reviewed(approved + line % "impl-review: pending task=t1 session=s" +
                                           line % "impl-review: completed requirements=0 polls=2 session=s"))

    IMPLEMENTATION = [
        {"title": "Guest pass opens areas the host lacks", "severity": 4, "requirements": [
            {"requirement": "Check every requested area.", "status": "Resolved",
             "evidence": [{"file": "src/passes/guestPassService.js", "line": 48, "snippet": "x"}]},
            {"requirement": "Log pass creation.", "status": "Sent", "evidence": []}]}]

    def test_the_code_review_keeps_only_the_kura_runs_resolved_or_evidenced_items(self):
        considered = self.build(files=(), extra={
            "kura-considered.with.json": considered_session(implementation=self.IMPLEMENTATION),
            "kura-considered.without.json": considered_session(implementation=self.IMPLEMENTATION)})
        self.assertEqual(considered["codeReview"], [
            {"requirement": "Check every requested area.", "status": "Resolved",
             "threat": "Guest pass opens areas the host lacks",
             "evidence": [{"file": "src/passes/guestPassService.js", "line": 48}]}])
        self.assertEqual(considered["codeThreats"], 1)
        self.assertEqual(considered["items"], [])


class TimelineTest(unittest.TestCase):
    """What Kura did in the Kura run: plan read, each denial with what it asked for, approval, code review."""

    DENIAL = ("Security requirements to address:\n\t[1] Check account ownership in full.\n\nDEFAULT ACTION: address every "
              "requirement.")

    def timeline(self, log, interventions=None, risks=()):
        run = {"kuraReview": kura_log.evidence(log.splitlines(True)), "interventions": interventions or []}
        items = [{"name": "Check account ownership", "title": "Show customers only their own data", "type": "Required",
                  "raisedWith": True, "requirementTexts": ["Check account ownership in full."]},
                 {"name": "Rate limit exports", "title": None, "type": "Suggested", "raisedWith": True,
                  "requirementTexts": []},
                 {"name": "Log failed logins", "title": None, "type": "Required", "raisedWith": False,
                  "requirementTexts": []}]
        steps = build_report.timeline(run, {"items": items, "codeReview": [{"status": "Resolved"}], "planThreats": 2}, risks)
        return [step["lead"] + step["strong"] + step["rest"] for step in steps]

    def test_a_denial_then_an_approval_then_the_code_review(self):
        line = "[2026-12-08 12:01:00.000] [INFO] [pid=2] %s\n"
        steps = self.timeline(PlanSectionTest.verdict(False, 1) + PlanSectionTest.verdict(True, 0) +
                              line % "impl-review: completed requirements=0 polls=1 session=s",
                              [{"source": "kura", "kind": "deny", "reason": self.DENIAL},
                               {"source": "other", "kind": "deny", "reason": "x"}])
        self.assertEqual(steps, [
            "Kura read the agent’s plan and found 2 risks.",
            "Kura blocked the plan and asked for: Show customers only their own data.",
            "The agent fixed the plan. Kura approved it.",
            "Kura checked the final code. It confirmed 1 fix."])

    def test_an_approval_alone_and_a_code_review_that_asked_for_more(self):
        line = "[2026-12-08 12:01:00.000] [INFO] [pid=2] %s\n"
        steps = self.timeline(PlanSectionTest.verdict(True, 0) +
                              line % "impl-review: completed requirements=2 polls=1 session=s")
        self.assertEqual(steps[1:], ["Kura approved the plan.", "Kura checked the final code. It confirmed 1 fix. "
                                                                "It asked for 2 more fixes in all."])

    def test_step_one_names_the_risks_and_step_two_the_fixes(self):
        steps = self.timeline(PlanSectionTest.verdict(False, 1) + PlanSectionTest.verdict(True, 0),
                              [{"source": "kura", "kind": "deny", "reason": self.DENIAL}],
                              risks=["one customer seeing another's data"])
        self.assertEqual(steps[:2], ["Kura read the agent’s plan and found 1 risk: one customer seeing another's data.",
                                     "Kura blocked the plan and asked for: Show customers only their own data."])

    def test_the_risks_come_from_outcomes(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write(PlanSectionTest.verdict(True, 0))
            with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                json.dump({"risks": ["harmful code in uploaded reports", " ", 3]}, out)
            self.assertEqual(build_report.build_data(run_dir)["timeline"][0]["rest"], ": harmful code in uploaded reports.")

    def test_only_the_baselines_session_never_says_no_risks(self):
        run = {"kuraReview": kura_log.evidence([PlanSectionTest.verdict(True, 0)]), "interventions": []}
        steps = build_report.timeline(run, {"items": [], "codeReview": [], "withLoaded": False})
        self.assertEqual(steps[0]["lead"] + steps[0]["rest"], "Kura read the agent\u2019s plan.")

    def test_no_review_no_steps_beyond_the_risks(self):
        self.assertEqual(build_report.timeline({"interventions": []}, None), [])

    def test_without_risks_or_plan_threats_it_gives_no_count(self):
        run = {"kuraReview": kura_log.evidence([PlanSectionTest.verdict(True, 0)]), "interventions": []}
        items = [{"name": "A", "title": None, "type": "Suggested", "raisedWith": True, "requirementTexts": []}] * 3
        steps = build_report.timeline(run, {"items": items, "codeReview": []})
        self.assertEqual(steps[0]["lead"] + steps[0]["rest"], "Kura read the agent\u2019s plan.")

    def test_without_the_fetched_items_it_never_says_no_risks(self):
        run = {"kuraReview": kura_log.evidence([PlanSectionTest.verdict(False, 1), PlanSectionTest.verdict(True, 0)]),
               "interventions": []}
        steps = [s["lead"] + s["strong"] + s["rest"] for s in build_report.timeline(run, None)]
        self.assertEqual(steps, ["Kura read the agent\u2019s plan.", "Kura blocked the plan.",
                                 "The agent fixed the plan. Kura approved it."])
        # Fetched but empty, after a denial: no count, and never "no risks".
        steps = [s["lead"] + s["strong"] + s["rest"] for s in build_report.timeline(run, {"items": [], "codeReview": []})]
        self.assertEqual(steps[0], "Kura read the agent\u2019s plan.")

    def test_an_unfinished_code_review_is_said_so(self):
        line = "[2026-12-08 12:01:00.000] [INFO] [pid=2] %s\n"
        steps = self.timeline(PlanSectionTest.verdict(True, 0) + line % "impl-review: pending task=t1 session=s")
        self.assertEqual(steps[-1], "Kura\u2019s check of the final code did not finish.")
        # One finished and one did not (or was replaced): the finished result shows, with a note.
        steps = self.timeline(PlanSectionTest.verdict(True, 0) + line % "impl-review: pending task=t1 session=s" +
                              line % "impl-review: completed requirements=1 polls=1 session=s" +
                              line % "impl-review: pending task=t2 session=s")
        self.assertEqual(steps[-1], "Kura checked the code. It confirmed 1 fix. It asked for 1 more fix in all. "
                                    "Some of its checks did not finish.")


class CheckOutcomesTest(unittest.TestCase):
    """check-outcomes: jargon, code names and long sentences in outcomes.json (an old "verdict" is ignored)."""

    GOOD = {"risks": ["harmful code in uploaded reports"],
            "verdict": {"without": "A report with harmful code can attack customers.",
                        "with": "Harmful code is removed before a report is saved."},
            "requirements": [{"requirement": "Sanitize HTML Report Content", "title": "Remove harmful code from reports",
                              "plain": "Harmful code in a report could run for customers.",
                              "without": {"handled": False, "plain": "Saves the file as it is.",
                                          "evidence": [{"plain": "Checks only that the file is text.", "file": "A.cs", "line": 2}]},
                              "with": {"handled": True, "plain": "Removes harmful code first.", "evidence": []}}]}

    def check(self, outcomes):
        with tempfile.TemporaryDirectory() as run_dir:
            if outcomes is not None:
                with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                    out.write(outcomes if isinstance(outcomes, str) else json.dumps(outcomes))
            out = io.StringIO()
            with redirect_stdout(out):
                code = build_report.main(["check-outcomes", run_dir])
            return build_report.check_outcomes(run_dir), code, out.getvalue()

    def test_plain_outcomes_pass(self):
        problems, code, printed = self.check(self.GOOD)
        self.assertEqual((problems, code), ([], 0))
        self.assertIn("outcomes check: ok", printed)
        self.assertEqual(self.check(None)[:2], ([], 0))  # nothing written yet

    def test_each_problem_is_listed(self):
        bad = json.loads(json.dumps(self.GOOD))
        bad["verdict"] = {"without": "Sanitize everything.", "with": None}  # ignored, whatever it holds
        bad["requirements"][0]["title"] = "Sanitize the CSP header"
        bad["risks"] = ["XSS in uploaded reports"]
        bad["requirements"][0]["with"]["plain"] = "Calls UploadTextCleaner.Clean() before saving."
        bad["requirements"][0]["without"]["evidence"][0]["plain"] = (
            "It checks only that the uploaded file is text and that it is not empty before it saves it.")
        problems, code, printed = self.check(bad)
        self.assertEqual(code, 1)
        joined = "\n".join(problems)
        self.assertFalse(any("verdict" in p for p in problems))
        self.assertIn('risks: plain words instead of "XSS"', joined)
        for word in ("Sanitize", "CSP", "header", "UploadTextCleaner", "Clean()"):
            self.assertIn('"%s"' % word, joined)
        self.assertIn("19 words, at most 15 per sentence", joined)
        self.assertIn("outcomes check: %d to fix" % len(problems), printed)
        self.assertEqual(printed.count("outcomes problem: "), len(problems))
        self.assertEqual(self.check("not json")[0], ["outcomes.json is not valid JSON"])

    def test_the_report_build_lists_the_problems(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                json.dump({"requirements": [{"requirement": "x", "title": "Check the session"}]}, out)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(build_report.main([run_dir]), 0)
        self.assertIn('outcomes problem: x.title: plain words instead of "session"', out.getvalue())
        self.assertIn("outcomes check: 1 to fix", out.getvalue())


@unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
class StoryPageTest(unittest.TestCase):
    """The page top to bottom: the two runs' table, what Kura changed (with a bonus note), what Kura did, folded details."""

    POINTS = [{"plain": "Any area can be put on a pass.", "file": "src/passes/guestPassService.js", "line": 48},
              {"plain": "No test checks the areas.", "file": None, "line": None}]

    def data(self, with_points=None):
        with TempRunDir("full") as run_dir:
            files = {
                "kura-considered.with.json": considered_session(requirement_row("Check account ownership", "Must", "High"),
                                                                 requirement_row("Rate limit exports", priority="High")),
                "kura-considered.without.json": considered_session(requirement_row("Encrypt stored secrets"),
                                                                    requirement_row("Audit pass creation"),
                                                                    requirement_row("Rotate signing keys")),
                "outcomes.json": {"verdict": {"without": "Any pass opens any area.", "with": "Passes open only your areas."},
                                  "requirements": [
                    judged("Check account ownership", False, True, title="Passes open only your areas",
                           points={"without": self.POINTS, "with": self.POINTS if with_points is None else with_points}),
                    judged("Rate limit exports", False, False, title="Limit exports"),
                    judged("Encrypt stored secrets", False, True), judged("Audit pass creation", True, True),
                    judged("Rotate signing keys", True, False)]}}
            for name, content in files.items():
                with open(os.path.join(run_dir, name), "w") as out:
                    json.dump(content, out)
            return build_report.build_data(run_dir)

    def test_your_own_tools_stepping_in_show_nowhere_in_the_report(self):
        with TempRunDir("live-plan-only") as run_dir:
            with open(os.path.join(run_dir, "without.jsonl"), "a") as stream:
                for event in AttributionTest().events_with_deny():
                    stream.write(json.dumps(event) + "\n")
            page = render_page(build_report.build_data(run_dir))  # raises if the page script throws
        self.assertIn("Generated by try-kura", page["text"])
        for gone in ("Your existing tools", "piping curl to a shell", "the hook"):
            self.assertNotIn(gone, page["text"])

    def counts(self, data):
        return {c[0]: c[1:] for c in render_page(data)["counts"]}

    def test_the_counts_come_from_the_kura_runs_review(self):
        data = self.data()
        kc = data["kuraConsidered"]
        plan, code = len(kc["planRisks"]), len(kc["codeCaught"])
        raised = [item for item in kc["items"] if item["raisedWith"]]
        required = len([item for item in raised if item["requiredWith"]])
        counts = self.counts(data)
        self.assertEqual(counts["Threats Kura found"],
                         [str(plan + code), "%d in the plan \u00b7 %d in the code" % (plan, code)])
        suggestions = counts["Kura\u2019s suggestions"]
        self.assertEqual(suggestions[0], str(len(raised) - required))
        self.assertEqual(suggestions[1:], ["+ %d required" % required] if required else [])

    def test_the_counts_with_a_threat_already_safe(self):
        # Its review: 2 plan risks, 1 code threat Kura found already safe (still counted as found), 2 suggestions.
        data = self.data()
        kc = data["kuraConsidered"]
        kc["planRisks"] = [{"risk": "Medium", "items": []}, {"risk": "Medium", "items": []}]
        kc["codeCaught"] = [dict(kc["codeCaught"][0], outcome="already_safe")] if kc["codeCaught"] else [
            {"outcome": "already_safe", "title": "t", "plain": "p", "evidence": [], "risk": "Medium"}]
        kc["items"] = [dict(item, raisedWith=True, requiredWith=False) for item in kc["items"][:2]]
        counts = self.counts(data)
        self.assertEqual(counts["Threats Kura found"], ["3", "2 in the plan \u00b7 1 in the code"])
        self.assertEqual(counts["Kura\u2019s suggestions"], ["2"])

    def test_required_items_go_in_the_grey_line_not_the_suggestion_count(self):
        data = self.data()
        kc = data["kuraConsidered"]
        kc["items"] = [dict(kc["items"][0], raisedWith=True, requiredWith=True),
                       dict(kc["items"][1], raisedWith=True, requiredWith=False),
                       dict(kc["items"][1], raisedWith=False, requiredWith=False)]
        self.assertEqual(self.counts(data)["Kura\u2019s suggestions"], ["1", "+ 1 required"])

    def test_a_real_zero_shows_0(self):
        data = self.data()
        kc = data["kuraConsidered"]
        kc["planRisks"], kc["codeCaught"], kc["items"] = [], [], []
        counts = self.counts(data)
        self.assertEqual(counts["Threats Kura found"], ["0", "0 in the plan \u00b7 0 in the code"])
        self.assertEqual(counts["Kura\u2019s suggestions"], ["0"])

    def test_only_the_baselines_review_loaded_shows_a_dash_never_0(self):
        # Kura's review of the run without it loaded, the Kura run's did not: what Kura found there is unknown.
        data = self.data()
        data["kuraConsidered"]["withLoaded"] = False
        counts = self.counts(data)
        self.assertEqual(counts["Threats Kura found"], ["\u2014"])
        self.assertEqual(counts["Kura\u2019s suggestions"], ["\u2014"])

    def test_a_failed_fetch_shows_a_dash_never_0(self):
        data = self.data()
        data["kuraConsidered"], data["kuraConsideredSkipped"] = None, "could not reach Clover"
        counts = self.counts(data)
        self.assertEqual(counts["Threats Kura found"], ["\u2014"])
        self.assertEqual(counts["Kura\u2019s suggestions"], ["\u2014"])

    def test_a_plan_only_run_splits_only_the_plan(self):
        data = self.data()
        data["mode"] = "plan-only"
        plan = len(data["kuraConsidered"]["planRisks"])
        self.assertEqual(self.counts(data)["Threats Kura found"], [str(plan), "%d in the plan" % plan])

    def test_the_story(self):
        data = self.data(with_points=[{"plain": "An area you lack is refused.", "file": "src/passes.js", "line": None}])
        page = render_page(data)
        # The top row first (the result, then Kura's counts), open; then what Kura did, then what it changed. An old
        # outcomes.json's verdict is not shown.
        self.assertEqual(page["runsIndex"], 0)
        self.assertEqual([t for t in page["sectionOrder"] if t in ("What Kura did", "What Kura changed")],
                         ["What Kura did", "What Kura changed"])
        self.assertFalse(page["runsFolded"])
        self.assertEqual(page["runs"], [["Result", "val no|Without Kura|Completed", "val yes|With Kura|Completed"]])
        self.assertEqual([c[0] for c in page["counts"]], ["Threats Kura found", "Kura\u2019s suggestions"])
        # No time, cost, turns or tokens anywhere: no tiles, no Overhead section.
        self.assertNotIn("run-tiles", build_report.render(data))
        for gone in ("Overhead", "Total time", "Cost (", "Turns", "Tokens (in"):
            self.assertNotIn(gone, page["text"])
        self.assertNotIn("Any pass opens any area", page["text"])
        self.assertNotIn("Files changed", page["text"])  # no time, cost or files changed anywhere
        # No plan threats in this fetch: the Kura run's requirements go in one "Other requirements" card, which spans
        # the row because it holds a Required item with its panels.
        (card,) = page["riskCards"]
        self.assertEqual((card["title"], card["wide"], card["chips"]), ("Other requirements", True, []))
        self.assertEqual(card["rows"], ["RequiredPasses open only your areasFixed after Kura asked",
                                        "SuggestedLimit exportsSuggested, not required"])
        (item,) = page["items"]
        self.assertEqual(item["title"], "RequiredPasses open only your areasFixed after Kura asked")
        without, kura = item["sides"]
        self.assertEqual((without["cls"], without["h"]), ("side no", "Without Kura · not done"))
        self.assertEqual((kura["cls"], kura["h"]), ("side yes", "With Kura · done"))
        self.assertEqual(without["files"], [["guestPassService.js:48", "src/passes/guestPassService.js"]])
        self.assertTrue(without["points"][0].startswith("Any area can be put on a pass."))
        self.assertEqual(kura["files"], [["passes.js", "src/passes.js"]])
        self.assertIn("Bonus: Encrypt stored secrets with. The run without Kura did not do this.", page["changedText"])
        self.assertIn("Done only without Kura: Rotate signing keys title. The run with Kura did not do this.",
                      page["changedText"])
        self.assertEqual(page["folds"][:2], ["Kura also suggested while it only watched the run without it (1)", "Run details"])
        # Every suggestion not shown above, one line each: not the Kura run's own (under its risk already), not the
        # bonus one, not the one done only without Kura.
        self.assertEqual(page["suggested"], ["Audit pass creation title \u2013 Audit pass creation plain."])
        self.assertNotIn("Not done in either run", page["text"])
        self.assertIn("Kura only suggests these. It does not require them.", page["text"])

        # The old labels are gone.
        for old in ("Must", "Optional", "handled", "Client view", "Internal diagnostic", "Kura interventions"):
            self.assertNotIn(old, page["text"].split("What Kura caught")[0], old)

    def test_identical_sides_collapse(self):
        kura = render_page(self.data())["items"][0]["sides"][1]
        self.assertEqual(kura["points"], [])
        self.assertIn("Same as without Kura (2 points)", kura["text"])
        kura = render_page(self.data(with_points=[self.POINTS[0], {"plain": "Extra areas are refused.", "file": None,
                                                                    "line": None}]))["items"][0]["sides"][1]
        self.assertEqual(kura["points"], ["Extra areas are refused."])
        self.assertIn("Same as without Kura (1 point)", kura["text"])

    def page_for(self, session, **state):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.with.json"), "w") as out:
                json.dump(session, out)
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write(PlanSectionTest.verdict(True, 0))
            names = [r["name"] for plan in session.get("plans") or [] for r in plan["requirements"]]
            with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                json.dump({"requirements": [judged(name, True, True) for name in names]}, out)
            data = build_report.build_data(run_dir)
        data.update(state)
        return render_page(data)

    def test_both_stages_always_show_with_their_empty_lines(self):
        page = self.page_for({"status": "Found", "plans": []}, codeReviewState="done")
        self.assertEqual(page["stages"], ["1 · Plan reviewAt the planbefore any code was written",
                                          "2 · Code reviewIn the codeafter the agent wrote it"])
        self.assertEqual(page["planQuiet"], ["Kura found no risks in the plan."])
        self.assertEqual(page["codeQuiet"], ["Kura\u2019s code review found nothing new."])
        self.assertNotIn("Nothing Kura raised was done only", page["text"])
        for state, line in (("unfinished", "Kura\u2019s code review did not finish."), ("none", "Kura did not review the code.")):
            with self.subTest(code=state):
                self.assertEqual(self.page_for({"status": "Found", "plans": []}, codeReviewState=state)["codeQuiet"], [line])
        for state, line in (("not_approved", "Kura did not approve the last plan."), ("none", "Kura did not review the plan.")):
            with self.subTest(plan=state):
                self.assertEqual(self.page_for({"status": "Found", "plans": []}, planReviewState=state)["planQuiet"], [line])
        self.assertEqual(self.page_for({"status": "Found", "plans": []}, mode="plan-only")["codeQuiet"],
                         ["Plan-only run: no code was written."])

    def risk_page(self, outcomes, without=None):
        # Two plan revisions: "Cross-account read" is found in both (one risk), with requirements a and b; "Slow
        # export" with c; d is under no threat.
        def row(rid, name, classification="Optional"):
            return dict(requirement_row(name, classification), id=rid)
        session = {"status": "Found", "implementation": [], "plans": [
            {"intervention_mode": "AnyTask", "requirements": [row("a", "Scope keys", "Must")], "threats": [
                {"title": "Information disclosure via cross-account read in [OrderService]", "threat_level": "High",
                 "severity": 4, "requirement_ids": ["a"]}]},
            {"intervention_mode": "AnyTask", "requirements": [row("a", "Scope keys", "Must"), row("b", "Log reads"),
                                                              row("c", "Page exports"), row("d", "Name files")],
             "threats": [{"title": "Information disclosure via cross-account read in [OrderService]", "threat_level": "High",
                          "severity": 4, "requirement_ids": ["a", "b"]},
                         {"title": "Denial of service via slow export in ExportController", "threat_level": "Medium",
                          "severity": 3, "requirement_ids": ["c"]}]}]}
        with TempRunDir("full") as run_dir:
            for name, value in (("kura-considered.with.json", session), ("outcomes.json", outcomes),
                                ("kura-considered.without.json", without)):
                if value is not None:
                    with open(os.path.join(run_dir, name), "w") as out:
                        json.dump(value, out)
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write(PlanSectionTest.verdict(True, 0))
            data = build_report.build_data(run_dir)
        return data, render_page(data)

    RISK_OUTCOMES = {"planRisks": [{"threat": "Information disclosure via cross-account read in [OrderService]",
                                    "title": "Seeing another customer's keys", "plain": "A key could read another customer's data."}],
                     "requirements": [judged("Scope keys", False, True), judged("Log reads", False, True)]}

    def test_each_plan_risk_holds_the_requirements_it_raised(self):
        data, page = self.risk_page(self.RISK_OUTCOMES)
        self.assertEqual([r["items"] for r in data["kuraConsidered"]["planRisks"]], [["Scope keys", "Log reads"], ["Page exports"]])
        self.assertEqual(data["kuraConsidered"]["otherItems"], ["Name files"])
        high, medium, other = page["riskCards"]
        self.assertEqual(high, {"wide": True, "chips": ["Kura required a fix", "Risk: High"], "title": "Seeing another customer's keys",
                                "plain": "A key could read another customer's data.",
                                "rows": ["RequiredScope keys titleFixed after Kura asked",
                                         "SuggestedLog reads titleSuggested, not requiredAdded anyway"]})
        # No plain words for it yet: its own title, cut to its point; suggestions only, so it is not wide.
        self.assertEqual((medium["wide"], medium["chips"], medium["title"], medium["plain"]),
                         (False, ["Suggestions only", "Risk: Medium"], "Denial of service via slow export", None))
        self.assertEqual(medium["rows"], ["SuggestedPage exportsSuggested, not required"])
        self.assertEqual((other["title"], other["chips"], other["rows"]),
                         ("Other requirements", [], ["SuggestedName filesSuggested, not required"]))
        # The Required item keeps its without/with panels.
        (item,) = page["items"]
        self.assertEqual([side["h"] for side in item["sides"]], ["Without Kura · not done", "With Kura · done"])
        # The unnamed risk waits for its plain words; until then step 01 keeps outcomes.json's risks.
        self.assertEqual(data["kuraConsidered"]["pending"], 1)
        # finish asks for it before opening the report: the risk, plus the two suggestions with no plain title.
        self.assertEqual(build_report.pending_outcomes(data), 3)
        named = dict(self.RISK_OUTCOMES, planRisks=[])
        self.assertEqual(build_report.pending_outcomes(self.risk_page(named)[0]) - build_report.pending_outcomes(data), 1)
        named = dict(self.RISK_OUTCOMES, risks=["old words"], planRisks=self.RISK_OUTCOMES["planRisks"] + [
            {"threat": "Denial of service via slow export in ExportController", "title": "Slow exports", "plain": "Exports could hang."}])
        step = self.risk_page(named)[0]["timeline"][0]
        self.assertEqual((step["lead"], step["rest"]), ("Kura read the agent\u2019s plan and found 2 risks",
                                                        ": seeing another customer's keys; slow exports."))
        self.assertIn("old words", self.risk_page(dict(self.RISK_OUTCOMES, risks=["old words"]))[0]["timeline"][0]["rest"])

    def test_the_fold_lists_only_suggestions_not_shown_under_a_risk(self):
        _, page = self.risk_page(self.RISK_OUTCOMES)
        self.assertNotIn("Kura also suggested", " ".join(page["folds"]))
        without = considered_session(requirement_row("Watch only"))
        _, page = self.risk_page(self.RISK_OUTCOMES, without=without)
        self.assertEqual(page["suggested"], ["Watch only"])

    def test_the_fold_says_its_suggestions_came_from_the_watch_only_review_not_the_top_rows_count(self):
        # The tile counts the Kura run's suggestions, while the fold lists those only
        # Kura's watch-only review of the run without it raised.
        without = considered_session(requirement_row("Watch only"), requirement_row("Watch too"))
        _, page = self.risk_page(self.RISK_OUTCOMES, without=without)
        self.assertIn("Kura also suggested while it only watched the run without it (2)", page["folds"])
        self.assertNotIn("Kura also suggested (not required) (2)", page["folds"])
        # The tile counts only the Kura run's own suggestions (Log reads, Page exports, Name files), never the fold's.
        self.assertEqual(page["counts"][1][:2], ["Kura\u2019s suggestions", "3"])

    def test_run_details_say_what_kura_reviewed_with_enforcement_off(self):
        # Enforcement off in Clover; the baseline's plan review raised items. The line must not
        # say Kura did not review.
        without = considered_session(requirement_row("Watch only"))
        data, _ = self.risk_page(self.RISK_OUTCOMES, without=without)
        data["strategy"] = "clover-toggle"
        data["runs"]["without"]["interventions"] = []
        cases = (({"plan": {"verdicts": 0}, "impl": {"accepted": 1, "completed": 1}}, True,
                  "Enforcement was off in Clover. Kura reviewed the plan and the code but did not step in."),
                 # Completed with no accepted task: the enforcement-off reply, not a code review.
                 ({"plan": {"verdicts": 0}, "impl": {"accepted": 0, "completed": 1}}, True,
                  "Enforcement was off in Clover. Kura reviewed the plan but did not step in."),
                 ({"plan": {"verdicts": 0}, "impl": {"accepted": 1, "completed": 1}}, False,
                  "Enforcement was off in Clover. Kura reviewed the code but did not step in."),
                 ({"plan": {"verdicts": 2}, "impl": {"completed": 0}}, False,
                  "Enforcement was off in Clover. Kura reviewed the plan but did not step in."),
                 ({}, False, "Enforcement was off in Clover. Kura did not review the plan or the code."))
        for review, raised, line in cases:
            data["runs"]["without"]["kuraReview"] = review
            for item in data["kuraConsidered"]["items"]:
                item["raisedWithout"] = raised and item["name"] == "Watch only"
            text = render_page(data)["text"]
            self.assertIn(line, text, review)
            if line.endswith("did not step in."):
                self.assertNotIn("did not review the plan or the code", text)
        # No log was captured and nothing else shows a review: unknown, never "did not review".
        data["baseline"]["kuraLogCaptured"] = False
        text = render_page(data)["text"]
        self.assertIn("Enforcement was off in Clover. Kura\u2019s log for this run was not captured, so it is unknown "
                      "whether Kura reviewed it.", text)
        self.assertNotIn("did not review the plan or the code", text)
        # A review that something else shows is still named.
        data["runs"]["without"]["kuraReview"] = {"plan": {"verdicts": 2}}
        self.assertIn("Kura reviewed the plan but did not step in.", render_page(data)["text"])
        data["runs"]["without"]["kuraReview"] = {}
        data["strategy"] = "plugin-off"
        self.assertIn("Kura was off. It did not review the plan or the code.", render_page(data)["text"])

    def test_a_required_item_not_yet_checked_waits(self):
        _, page = self.risk_page({"planRisks": self.RISK_OUTCOMES["planRisks"]})
        self.assertEqual(page["riskCards"][0]["rows"][0], "RequiredScope keysWaiting to be checked")

    def test_required_only_by_the_watch_only_review_is_a_suggestion_here(self):
        # The baseline's review required "Log reads"; the Kura run only suggested it.
        without = considered_session(requirement_row("Log reads", "Must"))
        _, page = self.risk_page(self.RISK_OUTCOMES, without=without)
        self.assertIn("SuggestedLog reads titleSuggested, not requiredAdded anyway", page["riskCards"][0]["rows"])
        self.assertEqual(page["riskCards"][0]["chips"][0], "Kura required a fix")  # Scope keys: the Kura run's own Must
        only = {"status": "Found", "implementation": [], "plans": [{"intervention_mode": "AnyTask", "requirements": [
            dict(requirement_row("Log reads"), id="b")], "threats": [{"title": "Leak via logs", "threat_level": "Medium",
                                                                    "requirement_ids": ["b"]}]}]}
        with TempRunDir("full") as run_dir:
            for name, value in (("kura-considered.with.json", only),
                                ("kura-considered.without.json", considered_session(requirement_row("Log reads", "Must")))):
                with open(os.path.join(run_dir, name), "w") as out:
                    json.dump(value, out)
            page = render_page(build_report.build_data(run_dir))
        self.assertEqual(page["riskCards"][0]["chips"], ["Suggestions only", "Risk: Medium"])

    def test_done_in_both_is_not_credited_to_kura_and_high_suggestions_keep_panels(self):
        outcomes = dict(self.RISK_OUTCOMES, requirements=[judged("Scope keys", True, True), judged("Log reads", False, True)])
        _, page = self.risk_page(outcomes)
        self.assertEqual(page["riskCards"][0]["rows"][0], "RequiredScope keys titleDone in both runs")
        # A High suggestion judged against both diffs keeps its panels, and its card spans the row.
        session_rows = {"status": "Found", "implementation": [], "plans": [{"intervention_mode": "AnyTask", "requirements": [
            dict(requirement_row("Log reads", "Optional", "High"), id="b")], "threats": [
            {"title": "Leak via logs", "threat_level": "High", "requirement_ids": ["b"]}]}]}
        with TempRunDir("full") as run_dir:
            for name, value in (("kura-considered.with.json", session_rows),
                                ("outcomes.json", {"requirements": [judged("Log reads", False, True)]})):
                with open(os.path.join(run_dir, name), "w") as out:
                    json.dump(value, out)
            page = render_page(build_report.build_data(run_dir))
        (card,) = page["riskCards"]
        self.assertTrue(card["wide"])
        self.assertEqual(card["chips"][0], "Suggestions only")
        self.assertIn("With Kura · done", page["changedText"])

    def test_missing_links_or_session_are_not_read_as_none(self):
        # An older fetch: the threat names a requirement, but the saved requirement has no id.
        session = {"status": "Found", "implementation": [], "plans": [{"intervention_mode": "AnyTask",
                   "requirements": [requirement_row("Log reads")],
                   "threats": [{"title": "Leak via logs", "threat_level": "Low", "requirement_ids": ["b"]}]}]}
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.with.json"), "w") as out:
                json.dump(session, out)
            page = render_page(build_report.build_data(run_dir))
        risk, other = page["riskCards"]
        self.assertEqual((risk["chips"], other["title"]), (["Risk: Low"], "Other requirements"))
        self.assertIn("Its requirements are listed under Other requirements.", page["changedText"])
        self.assertNotIn("Kura raised no requirement for it.", page["changedText"])
        # Only the baseline's session: nothing is said of what the Kura run's plan review found.
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.without.json"), "w") as out:
                json.dump(considered_session(requirement_row("A")), out)
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write(PlanSectionTest.verdict(True, 0))
            page = render_page(build_report.build_data(run_dir))
        self.assertEqual(page["planQuiet"], ["What Kura\u2019s plan review found was not fetched."])

    def test_a_risk_with_no_requirement_gets_no_outcome_chip(self):
        session = {"status": "Found", "implementation": [], "plans": [{"intervention_mode": "AnyTask", "requirements": [],
                   "threats": [{"title": "Leak via logs", "threat_level": "Low", "requirement_ids": []}]}]}
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.with.json"), "w") as out:
                json.dump(session, out)
            page = render_page(build_report.build_data(run_dir))
        (card,) = page["riskCards"]
        self.assertEqual(card["chips"], ["Risk: Low"])
        self.assertIn("Kura raised no requirement for it.", page["changedText"])

    def test_short_threat_titles_and_plan_risk_text_checks(self):
        self.assertEqual(build_report._short_threat_title("denial of service via [zip bomb] in [UploadValidator]"),
                         "Denial of service via zip bomb")
        self.assertEqual(build_report._short_threat_title("Cross-account read"), "Cross-account read")
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                json.dump({"planRisks": [{"threat": "t", "title": "Check the session", "plain": "Fine."}]}, out)
            problems = build_report.check_outcomes(run_dir)
        self.assertTrue(any(p.startswith('planRisks.t.title: plain words instead of "session"') for p in problems), problems)

    def test_no_section_without_data(self):
        with TempRunDir("full") as run_dir:
            page = render_page(build_report.build_data(run_dir))
        self.assertIsNone(page["items"])
        # The top row comes first, then the timeline.
        self.assertEqual(page["sectionOrder"][:2], ["", "What Kura did"])
        self.assertEqual(page["runsIndex"], 0)
        # An empty timeline adds no heading.
        with TempRunDir("full") as run_dir:
            data = build_report.build_data(run_dir)
        data["timeline"] = []
        page = render_page(data)
        self.assertNotIn("What Kura did", page["sectionOrder"])
        self.assertEqual(page["runsIndex"], 0)


THREAT_SAFE = {"title": "[Unauthorized File Access] via [ID Enumeration]", "severity": 4, "outcome": "Covered",
               "requirements": [], "covered_candidates": [{"requirement": "Filter by task and file id.", "evidence": [
                   {"file": "src/upload.js", "line": None, "snippet": "x"}]}]}
THREAT_FIXED = {"title": "[Memory Exhaustion] via [Large Uploads]", "severity": 3, "outcome": "Covered",
                "requirements": [{"requirement": "Hash files in chunks.", "status": "Sent", "evidence": [
                    {"file": "src/upload.js", "line": 40}]}], "covered_candidates": []}
THREAT_OPEN = {"title": "[Log Leak] via [Errors]", "severity": 2, "outcome": "Open",
               "requirements": [{"requirement": "Hide error details.", "status": "Open", "evidence": []}]}


class CodeCaughtTest(unittest.TestCase):
    """What Kura's code review caught: one item per threat of the Kura run's code review."""

    def build(self, outcomes=None, threats=(THREAT_SAFE, THREAT_FIXED, THREAT_OPEN)):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "kura-considered.with.json"), "w") as out:
                json.dump(considered_session(implementation=list(threats)), out)
            with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                log_file.write(PlanSectionTest.verdict(True, 0))
            if outcomes is not None:
                with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                    json.dump(outcomes, out)
            return build_report.build_data(run_dir)

    OUTCOMES = {"requirements": [], "codeReview": [
        {"threat": THREAT_SAFE["title"], "title": "Others' files stay hidden", "plain": "One customer could open another's file.",
         "outcome": "already_safe", "safeBecause": "Each file is looked up by its task too.", "withoutHandled": True},
        {"threat": "[memory exhaustion]  via [large uploads]", "title": "Big uploads at once", "plain": "Many big uploads could fill memory.",
         "outcome": "fixed", "withoutHandled": False},
        {"threat": THREAT_OPEN["title"], "title": "Error details", "plain": "Errors could show inner details.",
         "outcome": "not_fixed", "safeBecause": "ignored unless already safe", "withoutHandled": False}]}

    def test_items_from_outcomes_highest_risk_first(self):
        kc = self.build(self.OUTCOMES)["kuraConsidered"]
        caught = kc["codeCaught"]
        self.assertEqual([(c["title"], c["risk"], c["outcome"]) for c in caught],
                         [("Others' files stay hidden", "High", "already_safe"), ("Big uploads at once", "Medium", "fixed"),
                          ("Error details", "Low", "not_fixed")])
        self.assertEqual(caught[0]["safeBecause"], "Each file is looked up by its task too.")
        self.assertIsNone(caught[2]["safeBecause"])
        # Already safe: the guard's file; fixed: the fix's file and line.
        self.assertEqual(caught[0]["evidence"], [{"file": "src/upload.js", "line": None}])
        self.assertEqual(caught[1]["evidence"], [{"file": "src/upload.js", "line": 40}])
        self.assertEqual([c["withoutHandled"] for c in caught], [True, False, False])
        self.assertEqual(kc["pending"], 0)

    def test_without_outcomes_clovers_record_decides_and_items_wait(self):
        kc = self.build()["kuraConsidered"]
        self.assertEqual([c["outcome"] for c in kc["codeCaught"]], ["already_safe", "fixed", "not_fixed"])
        self.assertEqual([c["title"] for c in kc["codeCaught"]], [None, None, None])
        self.assertEqual(kc["pending"], 3)
        self.assertEqual(build_report.pending_outcomes(self.build()), 3)
        # A missing withoutHandled still waits: the honesty line depends on it.
        partial = {"codeReview": [dict(e) for e in self.OUTCOMES["codeReview"]]}
        del partial["codeReview"][0]["withoutHandled"]
        self.assertEqual(self.build(partial)["kuraConsidered"]["pending"], 1)
        # Already safe needs its reason; a near-miss title judges nothing (exact titles only).
        partial = {"codeReview": [dict(e) for e in self.OUTCOMES["codeReview"]]}
        del partial["codeReview"][0]["safeBecause"]
        partial["codeReview"][2]["threat"] = "[Log Leaks] via [Errors]"
        self.assertEqual(self.build(partial)["kuraConsidered"]["pending"], 2)

    def test_a_threat_is_fixed_only_when_every_requirement_is(self):
        half = {"title": "Two asks", "severity": 3, "outcome": "Open", "requirements": [
            {"requirement": "One.", "status": "Resolved", "evidence": []}, {"requirement": "Two.", "status": "Open", "evidence": []}]}
        self.assertEqual(self.build(threats=(half,))["kuraConsidered"]["codeCaught"][0]["outcome"], "not_fixed")
        half["requirements"][1]["status"] = "Resolved"
        self.assertEqual(self.build(threats=(half,))["kuraConsidered"]["codeCaught"][0]["outcome"], "fixed")

    def test_check_outcomes_reads_the_code_review_text(self):
        bad = {"codeReview": [{"threat": "t", "title": "Check the session", "plain": "Fine.", "outcome": "maybe",
                               "safeBecause": "The endpoint filters it."}]}
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "outcomes.json"), "w") as out:
                json.dump(bad, out)
            problems = build_report.check_outcomes(run_dir)
        self.assertIn("codeReview.t.outcome: must be fixed, already_safe or not_fixed", problems)
        self.assertTrue(any(p.startswith('codeReview.t.title: plain words instead of "session"') for p in problems))
        self.assertTrue(any(p.startswith('codeReview.t.safeBecause: plain words instead of "endpoint"') for p in problems))

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_top_tile_the_timeline_and_the_cards_agree_on_the_code_review(self):
        for outcomes, step in ((self.OUTCOMES, "Kura checked the final code for 3 threats: 1 fixed, 1 already safe, 1 not fixed."),
                               (None, None)):
            data = self.build(outcomes) if outcomes else self.build(threats=())
            # Its code review finished (the Kura log of the fixture holds only the plan verdict).
            data["runs"]["with"].setdefault("kuraReview", {})["impl"] = {"accepted": 1, "completed": 1}
            data["timeline"] = build_report.timeline(data["runs"]["with"], data["kuraConsidered"])
            page = render_page(data)
            cards = len(page["codeCards"] or [])
            threats = page["counts"][0]
            self.assertEqual(threats[2].split(" \u00b7 ")[1], "%d in the code" % cards)
            code_step = [s for s in page["steps"] if s.startswith("Kura checked the final code")]
            if cards:
                self.assertEqual(code_step, [step])
                self.assertNotIn("found nothing new", page["text"])
            else:
                self.assertEqual(code_step, ["Kura checked the final code. It found nothing new."])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_the_section(self):
        page = render_page(self.build(self.OUTCOMES))
        # Inside What Kura changed, its second stage; no section of its own.
        self.assertEqual(page["sectionOrder"][0:3], ["", "What Kura did", "What Kura changed"])
        safe, fixed, still = page["codeCards"]
        self.assertEqual(safe["chips"], [["chip outcome safe", "Already safe \u2013 Kura checked"], ["chip", "Risk: High"]])
        self.assertEqual(fixed["chips"][0], ["chip outcome fixed", "Fixed after Kura asked"])
        self.assertEqual(still["chips"][0], ["chip outcome open", "Not fixed"])
        self.assertEqual(safe["title"], "Others' files stay hidden")
        self.assertIn("Others' files stay hiddenOne customer could open another's file.", safe["text"])
        self.assertIn("Safe because Each file is looked up by its task too.", safe["text"])
        self.assertIn("The run without Kura also guarded against this.", safe["text"])
        self.assertNotIn("also guarded", fixed["text"])
        self.assertEqual(fixed["files"], ["upload.js:40"])
        self.assertEqual(page["codeQuiet"], [])
        self.assertNotIn("Nothing Kura raised was done only", page["changedText"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_no_section_without_code_review_threats(self):
        page = render_page(self.build({"requirements": []}, threats=()))
        self.assertIsNone(page["codeCards"])
        self.assertEqual(len(page["codeQuiet"]), 1)

    def test_the_review_states_come_from_kuras_log(self):
        line = "[2026-12-08 12:01:00.000] [INFO] [pid=2] %s\n"
        for log, plan, code in ((PlanSectionTest.verdict(True, 0), "approved", "none"),
                                (PlanSectionTest.verdict(False, 1), "not_approved", "none"),
                                (PlanSectionTest.verdict(True, 0) + line % "impl-review: pending task=t1 session=s", "approved", "unfinished"),
                                (PlanSectionTest.verdict(True, 0) + line % "impl-review: pending task=t1 session=s" +
                                 line % "impl-review: completed requirements=0 polls=1 session=s", "approved", "done"),
                                ("", "none", "none")):
            with TempRunDir("full") as run_dir:
                with open(os.path.join(run_dir, "with.kura.log"), "w") as log_file:
                    log_file.write(log)
                data = build_report.build_data(run_dir)
            with self.subTest(plan=plan, code=code):
                self.assertEqual((data["planReviewState"], data["codeReviewState"]), (plan, code))


class SelectionTest(unittest.TestCase):
    """How compete chose the task (selection.json, score_run.py select): one line in Run details."""

    LOSERS = [{"title": "Add CSV export", "summary": "Kura found 2 risks in the plan and made 1 suggestion.", "costUsd": 9.5},
              {"title": "Log session end", "summary": "Kura found nothing; the run hit its time limit.", "timedOut": True}]
    WINNER = {"title": "Share boards", "summary": "Kura blocked the plan once.", "winner": True, "costUsd": 4.25}

    def build(self, selection):
        with TempRunDir("full") as run_dir:
            if selection is not None:
                with open(os.path.join(run_dir, "selection.json"), "w") as out:
                    out.write(selection if isinstance(selection, str) else json.dumps(selection))
            return build_report.build_data(run_dir)

    def test_the_selection_keeps_only_the_count_and_the_other_tasks_findings(self):
        data = self.build({"chosenFrom": 3, "winner": "/tmp/w", "runs": [self.WINNER] + self.LOSERS})
        # No cost and no time: the report shows neither.
        self.assertEqual(data["selection"], {"tried": 3, "others": [
            {"title": "Add CSV export", "summary": "Kura found 2 risks in the plan and made 1 suggestion."},
            {"title": "Log session end", "summary": "Kura found nothing."}]})

    def test_a_given_task_or_a_bad_file_has_no_selection(self):
        for selection in (None, "not json", ["a"], {}, {"chosenFrom": 3, "runs": "x"}, {"chosenFrom": True, "runs": []},
                          {"chosenFrom": 1, "runs": [self.WINNER]}):
            with self.subTest(selection=selection):
                self.assertIsNone(self.build(selection)["selection"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_run_details_say_how_the_task_was_chosen(self):
        page = render_page(self.build({"chosenFrom": 3, "runs": [self.WINNER] + self.LOSERS}))
        line = ("3 tasks were tried with Kura. This is the one where Kura did the most. In the others: "
                "\u201cAdd CSV export\u201d \u2013 Kura found 2 risks in the plan and made 1 suggestion; "
                "\u201cLog session end\u201d \u2013 Kura found nothing.")
        self.assertIn(line, page["runDetails"])
        self.assertEqual(page["text"].count("tasks were tried"), 1)  # only there
        self.assertNotIn("time limit", page["text"])

    @unittest.skipUnless(shutil.which("node"), "node is needed to render the page")
    def test_a_given_task_says_nothing_about_choosing(self):
        self.assertNotIn("tasks were tried", render_page(self.build(None))["text"])


class MainTest(unittest.TestCase):
    def test_writes_report_and_prints_its_path(self):
        with TempRunDir("full") as run_dir:
            code, out, _ = run_main([run_dir])

            report = os.path.join(run_dir, "report.html")
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), report)
            with open(report) as report_file:
                html = report_file.read()
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertEqual(embedded_data(html)["task"]["key"], "SHOP-142")

    def test_requirement_files_are_copied_into_the_run_dir(self):
        with TempRunDir("full") as run_dir:
            code, out, err = run_main([run_dir, "--considered-without", os.path.join(CONSIDERED, "without.json"),
                                       "--considered-with", os.path.join(CONSIDERED, "with.json"),
                                       "--outcomes", os.path.join(CONSIDERED, "outcomes.json")])

            self.assertEqual(code, 0, err)
            for name in ("kura-considered.without.json", "kura-considered.with.json", "outcomes.json"):
                self.assertTrue(os.path.isfile(os.path.join(run_dir, name)), name)
            # The report path, then "outcomes pending: N" (the fixture's outcomes.json has no plain text).
            with open(out.splitlines()[0]) as report_file:
                considered = embedded_data(report_file.read())["kuraConsidered"]
        self.assertEqual(len(considered["items"]), 4)

    def test_a_missing_requirement_file_fails_before_the_report(self):
        with TempRunDir("full") as run_dir:
            code, _, err = run_main([run_dir, "--considered-with", os.path.join(run_dir, "nope.json")])
            self.assertFalse(os.path.exists(os.path.join(run_dir, "report.html")))
        self.assertNotEqual(code, 0)
        self.assertIn("nope.json", err)

    def test_missing_meta_fails_with_message(self):
        with TempRunDir("full") as run_dir:
            os.remove(os.path.join(run_dir, "meta.json"))

            code, _, err = run_main([run_dir])

            self.assertFalse(os.path.exists(os.path.join(run_dir, "report.html")))
        self.assertNotEqual(code, 0)
        self.assertIn("meta.json", err)

    def test_invalid_meta_fails_with_message(self):
        with TempRunDir("full") as run_dir:
            with open(os.path.join(run_dir, "meta.json"), "w") as meta_file:
                meta_file.write("{not json")

            code, _, err = run_main([run_dir])
        self.assertNotEqual(code, 0)
        self.assertIn("meta.json", err)

    def test_usage_error(self):
        code, _, err = run_main([])

        self.assertNotEqual(code, 0)
        self.assertIn("usage", err.lower())


if __name__ == "__main__":
    unittest.main()
