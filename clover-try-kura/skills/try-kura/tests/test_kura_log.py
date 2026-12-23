import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
FIXTURES = os.path.join(HERE, "fixtures", "kura_log")

_spec = importlib.util.spec_from_file_location("kura_log", os.path.join(SCRIPTS, "kura_log.py"))
kura_log = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kura_log)


def line(message, pid=1, level="INFO"):
    return "[2026-12-03 18:32:04.038] [%s] [pid=%d] %s\n" % (level, pid, message)


class SessionLinesTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.root)

    def write_log(self, *lines, name=".clover-hook.log"):
        path = os.path.join(self.root, name)
        with open(path, "w") as log_file:
            log_file.writelines(lines)
        return path

    def test_keeps_only_the_sessions_lines(self):
        path = self.write_log(line("verdict approved=true must=0 elapsed=1.0s session=s-1"),
                              line("verdict approved=false must=2 elapsed=1.0s session=s-10"),
                              line("action=exit0 reason=approved session=s-1"))

        lines = kura_log.session_lines([path], {"s-1"})

        self.assertEqual([l.split("] ", 3)[3].strip() for l in lines],
                         ["verdict approved=true must=0 elapsed=1.0s session=s-1", "action=exit0 reason=approved session=s-1"])

    def test_a_line_without_a_session_belongs_to_the_session_its_process_logged(self):
        path = self.write_log(line("should_review_plan: md write intercepted path=/w/.try-kura/plans/p.md session=s-1", pid=7),
                              line("should_review_plan: auth failed err=401", pid=7, level="WARN"),
                              line("should_review_plan: auth failed err=401", pid=8, level="WARN"))

        lines = kura_log.session_lines([path], {"s-1"})

        self.assertEqual(len(lines), 2)
        self.assertIn("auth failed", lines[1])
        self.assertIn("pid=7", lines[1])

    def test_default_logs_include_the_rotated_log_first(self):
        data = os.path.join(self.root, "plugins", "data", "clover-clover-security")
        os.makedirs(data)
        for name in (".clover-hook.log", ".clover-hook.log.old"):
            open(os.path.join(data, name), "w").close()

        logs = kura_log.default_logs(self.root)

        self.assertEqual([os.path.basename(path) for path in logs], [".clover-hook.log.old", ".clover-hook.log"])

    def test_session_ids_of_both_transcript_kinds(self):
        transcript = os.path.join(self.root, "t.jsonl")
        with open(transcript, "w") as stream:
            stream.write('{"type": "system", "subtype": "init", "session_id": "headless"}\n')
            stream.write('{"type": "user", "sessionId": "interactive", "message": {}}\nnot json\n')

        self.assertEqual(kura_log.session_ids(transcript), {"headless", "interactive"})

    def test_missing_logs_give_no_lines(self):
        self.assertEqual(kura_log.session_lines([os.path.join(self.root, "nope.log")], {"s-1"}), [])

    def test_default_logs_are_every_kura_plugin_data_log(self):
        for plugin in ("clover-clover-security", "clover-local-clover-security-local"):
            os.makedirs(os.path.join(self.root, "plugins", "data", plugin))
            open(os.path.join(self.root, "plugins", "data", plugin, ".clover-hook.log"), "w").close()

        logs = kura_log.default_logs(self.root)

        self.assertEqual(sorted(os.path.basename(os.path.dirname(path)) for path in logs),
                         ["clover-clover-security", "clover-local-clover-security-local"])


class HasSessionTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.log = os.path.join(self.root, ".clover-hook.log")
        with open(self.log, "w") as log_file:
            log_file.write(line("session-baseline: session=s-1 source=startup recorded"))

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_a_session_kura_logged_is_found(self):
        self.assertEqual(kura_log.main(["has-session", "s-1", self.log]), 0)

    def test_a_session_kura_never_logged_is_not(self):
        self.assertEqual(kura_log.main(["has-session", "s-2", self.log]), 1)


class ExtractTest(unittest.TestCase):
    """A repeat `finish` runs extract again; by then Kura's log may have rotated."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.transcript = os.path.join(self.root, "with.jsonl")
        with open(self.transcript, "w") as stream:
            stream.write(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}) + "\n")
        self.out = os.path.join(self.root, "with.kura.log")
        self.first = [line("session-baseline: session=s-1 recorded"),
                      line("verdict approved=true must=0 elapsed=1.0s session=s-1")]

    def tearDown(self):
        shutil.rmtree(self.root)

    def extract(self, *log_lines):
        log = os.path.join(self.root, ".clover-hook.log")
        with open(log, "w") as log_file:
            log_file.writelines(log_lines)
        self.assertEqual(kura_log.main(["extract", self.transcript, self.out, log]), 0)
        with open(self.out) as out_file:
            return out_file.readlines()

    def test_a_rotated_log_keeps_the_saved_lines(self):
        self.extract(*self.first)
        self.assertEqual(self.extract(), self.first)

    def test_a_log_holding_only_some_of_the_saved_lines_keeps_them_all(self):
        self.extract(*self.first)
        self.assertEqual(self.extract(self.first[1]), self.first)

    def test_new_lines_after_a_rotation_keep_the_rotated_away_ones(self):
        self.extract(*self.first)
        later = line("action=exit0 reason=approved session=s-1")
        self.assertEqual(self.extract(self.first[1], later), self.first + [later])

    def test_new_lines_replace_the_saved_ones(self):
        self.extract(*self.first)
        later = self.first + [line("action=exit0 reason=approved session=s-1")]
        self.assertEqual(self.extract(*later), later)


def fixture_lines(name):
    with open(os.path.join(HERE, "fixtures", "kura_log", name)) as log_file:
        return log_file.readlines()


class ReviewedTest(unittest.TestCase):
    """Whether Kura actually reviewed, from logs in the plugin's own format: with enforcement Off the
    backend answers at once (no review needed; a code review completed with no task), which is no review."""

    def test_the_enforcement_off_replies_are_no_review(self):
        found = kura_log.evidence(fixture_lines("baseline-enforcement-off.log"))

        self.assertEqual(found["plan"]["reviewNeeded"], 0)
        self.assertEqual(found["plan"]["verdicts"], 0)
        self.assertEqual(found["impl"]["accepted"], 0)

    def test_the_kura_run_shows_its_reviews(self):
        found = kura_log.evidence(fixture_lines("kura-reviewed.log"))

        self.assertEqual(found["plan"]["reviewNeeded"], 1)
        self.assertEqual(found["plan"]["verdicts"], 1)
        self.assertEqual(found["impl"]["accepted"], 2)  # two tasks, each pending, polled, then completed

    def test_review_needed_for_another_markdown_file_is_not_the_plan(self):
        found = kura_log.evidence([line("should_review_plan: md write intercepted path=/w/README.md session=s", pid=3),
                                   line("should_review_plan: review needed path=/w/README.md session=s", pid=3)])

        self.assertEqual(found["plan"]["reviewNeeded"], 0)

    def test_a_completion_with_polls_counts_without_its_pending_line(self):
        # The pending line rotated out of the log; the polls show the backend ran a review.
        found = kura_log.evidence([line("impl-review: completed requirements=1 polls=2 elapsed=4.2s session=s", pid=9)])

        self.assertEqual(found["impl"]["accepted"], 1)

    def test_an_immediate_completion_with_requirements_is_a_review(self):
        # The backend may answer at once with findings and no task: only an empty instant reply is "off".
        found = kura_log.evidence([line("impl-review: completed requirements=2 session=s", pid=4)])

        self.assertEqual(found["impl"]["accepted"], 1)

    def test_a_task_collected_by_a_later_hook_counts_once(self):
        found = kura_log.evidence([
            line("impl-review: pending task=t1 session=s", pid=1),
            line("claude impl-review: event=stop session=s action=keep_pending task=t1 diff_hash=h", pid=1),
            line("claude impl-review: event=user_prompt_submit session=s action=collected task=t1 diff_hash=h requirements=0", pid=2),
        ])

        self.assertEqual(found["impl"]["accepted"], 1)


class EvidenceTest(unittest.TestCase):
    def evidence(self, *messages):
        return kura_log.evidence([line(message) for message in messages])

    def test_a_relative_plan_path_is_the_plan(self):
        # The runner tells Claude to write `.try-kura/plans/plan.md`; the gate logs the path as the tool gave it.
        evidence = kura_log.evidence([
            line("should_review_plan: md write intercepted path=.try-kura/plans/plan.md session=s", pid=3),
            line("verdict approved=false must=1 elapsed=1.0s session=s", pid=3)])

        self.assertEqual((evidence["plan"]["verdicts"], evidence["plan"]["denied"]), (1, 1))

    def test_a_verdict_is_a_plan_review(self):
        evidence = self.evidence("verdict approved=false must=2 elapsed=1.0s session=s",
                                 "verdict approved=true must=0 elapsed=1.0s session=s",
                                 "action=exit0 reason=approved session=s")

        self.assertEqual(evidence["plan"]["verdicts"], 2)
        self.assertEqual(evidence["plan"]["mustMax"], 2)
        self.assertEqual(evidence["plan"]["failOpen"], [])

    def test_the_write_gate_failures_are_plan_fail_opens(self):
        evidence = self.evidence("should_review_plan: auth failed err=401",
                                 "should_review_plan: POST failed session=s err=timeout",
                                 "should_review_plan: parse response error session=s err=eof")

        self.assertEqual(evidence["plan"]["failOpen"], ["auth_failed", "server_unreachable", "bad_response"])
        self.assertEqual(evidence["plan"]["verdicts"], 0)

    def test_review_exits_other_than_a_judgement_are_fail_opens(self):
        evidence = self.evidence("action=exit0 reason=hook_deadline session=s err=x",
                                 "action=exit0 reason=poll_timeout polls=40 session=s",
                                 "action=exit0 reason=hook_deadline session=s err=y",
                                 "action=exit0 reason=reviews_exhausted review_count=3 session=s",
                                 "action=exit0 reason=empty_plan session=s")

        self.assertEqual(evidence["plan"]["failOpen"], ["hook_deadline", "poll_timeout"])

    def test_only_reviews_of_the_plans_directory_count_as_plan_reviews(self):
        evidence = kura_log.evidence([
            line("should_review_plan: md write intercepted path=/w/README.md session=s", pid=1),
            line("should_review_plan: review needed path=/w/README.md session=s", pid=1),
            line("verdict approved=true must=0 elapsed=1.0s session=s", pid=1),
            line("should_review_plan: md write intercepted path=/w/.try-kura/plans/plan.md session=s", pid=2),
            line("should_review_plan: POST failed session=s err=timeout", pid=2),
        ])

        self.assertEqual(evidence["plan"]["verdicts"], 0)
        self.assertEqual(evidence["plan"]["failOpen"], ["server_unreachable"])

    def test_a_backend_that_did_not_answer_is_its_own_reason(self):
        # The plugin's words when it skips a backend that did not answer in the last minute (net.go).
        evidence = kura_log.evidence([
            line("should_review_plan: md write intercepted path=/w/.try-kura/plans/plan.md session=s", pid=2),
            line("should_review_plan: POST failed session=s err=clover backend did not answer "
                 "(skipped: no answer within the last 1m0s)", pid=2),
        ])

        self.assertEqual(evidence["plan"]["failOpen"], ["backend_unresponsive"])

    def test_a_run_whose_backend_did_not_answer(self):
        # The plan write failed open, the code review later went through.
        with open(os.path.join(FIXTURES, "backend-did-not-answer.log")) as log:
            evidence = kura_log.evidence(log.readlines())

        self.assertEqual(kura_log.failed_reviews(evidence), [
            {"step": "plan", "reasons": ["backend_unresponsive"], "backendDown": True}])

    def test_failed_reviews_names_each_step_and_whether_the_backend_was_down(self):
        evidence = kura_log.evidence([
            line("action=exit0 reason=parse_error err=x", pid=1),
            line("impl-review: action=fail_open reason=impl_server_unreachable session=s err=x", pid=3),
        ])

        self.assertEqual(kura_log.failed_reviews(evidence), [
            {"step": "plan", "reasons": ["parse_error"], "backendDown": False},
            {"step": "code", "reasons": ["impl_server_unreachable"], "backendDown": True}])

    def test_failed_reviews_is_empty_for_a_clean_run(self):
        with open(os.path.join(FIXTURES, "kura-reviewed.log")) as log:
            self.assertEqual(kura_log.failed_reviews(kura_log.evidence(log.readlines())), [])

    def test_the_failed_open_command_exits_1_and_says_why(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kura_log.main(["failed-open", os.path.join(FIXTURES, "backend-did-not-answer.log")])

        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "kura review not valid: plan: backend did not answer (backend_unresponsive)\n")

    def test_the_failed_open_command_is_quiet_for_a_clean_or_missing_log(self):
        for path in (os.path.join(FIXTURES, "kura-reviewed.log"), "/nonexistent/with.kura.log"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(kura_log.main(["failed-open", path]), 0)
            self.assertEqual(out.getvalue(), "")

    def test_a_plan_path_with_spaces_is_still_the_plan(self):
        evidence = kura_log.evidence([
            line("should_review_plan: md write intercepted path=/Users/a/Application Support/w/.try-kura/plans/p.md session=s"),
            line("verdict approved=true must=0 elapsed=1.0s session=s"),
        ])

        self.assertEqual(evidence["plan"]["verdicts"], 1)

    def test_a_write_the_backend_did_not_take_as_a_plan(self):
        evidence = self.evidence("should_review_plan: no review needed path=/w/.try-kura/plans/notes.md session=s")

        self.assertEqual(evidence["plan"]["notReviewed"], 1)
        self.assertEqual(evidence["plan"]["failOpen"], [])

    def test_implementation_review_outcomes(self):
        evidence = self.evidence(
            "stop-implementation-review: event=Stop session=s action=submit reason=new_diff base=x",
            "impl-review: pending task=t1 session=s",
            "impl-review: completed requirements=2 polls=3 elapsed=9.0s session=s",
            "stop-implementation-review: event=Stop session=s action=skip reason=no_session_edits",
            "impl-review: action=fail_open reason=impl_server_unreachable session=s err=x",
            "stop-implementation-review: event=Stop session=s action=skip reason=auth_failed err=401")

        impl = evidence["impl"]
        self.assertEqual(impl["submitted"], 1)
        self.assertEqual(impl["completed"], 1)
        self.assertEqual(impl["requirements"], 2)
        self.assertEqual(impl["failOpen"], ["impl_server_unreachable", "auth_failed"])
        self.assertEqual(impl["skipped"], ["no_session_edits"])
        self.assertFalse(impl["featureOff"])

    def test_implementation_review_feature_off(self):
        for message in ("impl-review: feature off endpoint=/Hooks/SubmitImplementationReview session=s",
                        "stop-implementation-review: event=Stop session=s action=skip reason=feature_off_remembered"):
            self.assertTrue(self.evidence(message)["impl"]["featureOff"], message)

    def test_no_lines_is_no_evidence_of_anything(self):
        evidence = kura_log.evidence([])

        self.assertEqual(evidence["plan"], {"verdicts": 0, "reviewNeeded": 0, "mustMax": 0, "failOpen": [], "notReviewed": 0,
                                            "denied": 0, "lastApproved": None, "lastMust": None})
        self.assertEqual(evidence["impl"]["submitted"], 0)

    def test_verdicts_record_denials_and_the_last_approval(self):
        line = "[2026-12-08 12:00:00.000] [INFO] [pid=1] verdict approved=%s must=%d elapsed=1s session=s"
        evidence = kura_log.evidence([line % ("false", 2), line % ("false", 1), line % ("true", 0)])

        self.assertEqual({k: evidence["plan"][k] for k in ("verdicts", "mustMax", "denied", "lastApproved", "lastMust")},
                         {"verdicts": 3, "mustMax": 2, "denied": 2, "lastApproved": True, "lastMust": 0})


if __name__ == "__main__":
    unittest.main()
