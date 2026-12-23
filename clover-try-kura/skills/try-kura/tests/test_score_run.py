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

_spec = importlib.util.spec_from_file_location("score_run", os.path.join(SCRIPTS, "score_run.py"))
score_run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(score_run)


def verdict(approved):
    return "[2026-12-21 12:00:00.000] [INFO] [pid=1] verdict approved=%s must=0 elapsed=1s session=s\n" % (
        "true" if approved else "false")


def requirement(name, classification="Optional", priority="Medium"):
    return {"name": name, "classification": classification, "priority": priority, "status": "Pending"}


class ScoreRunTest(unittest.TestCase):
    """Each "with Kura" run is scored by how much Kura did in it; the most active one becomes the comparison."""

    def setUp(self):
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_dir(self, name, title=None, denials=0, requirements=(), plan_threats=0, code_threats=0, covered=0,
                timed_out=False, cost=None, considered=True, loaded=True, failed_open=False, reviewed=True,
                finished=True):
        path = os.path.join(self.root, name)
        os.makedirs(path)
        with open(os.path.join(path, "meta.json"), "w") as out:
            json.dump({"task": {"title": title or name}, "runs": {"with": {
                "timedOut": timed_out, "kuraLoaded": loaded, "exitCode": 0 if finished else None}}}, out)
        with open(os.path.join(path, "with.kura.log"), "w") as out:
            out.writelines([verdict(False)] * denials + [verdict(True)] * reviewed)
            if failed_open:
                out.write("[2026-12-21 12:00:00.000] [INFO] [pid=1] action=exit0 reason=network_error session=s\n")
        if cost is not None:
            with open(os.path.join(path, "with.jsonl"), "w") as out:
                out.write(json.dumps({"type": "result", "total_cost_usd": cost}) + "\n")
        if considered:
            with open(os.path.join(path, "kura-considered.with.json"), "w") as out:
                json.dump({"status": "Found", "plans": [] if not reviewed else [
                    {"requirements": list(requirements), "threats": [{"title": "t%d" % i} for i in range(plan_threats)]}],
                    "implementation": [{"title": "c%d" % i, "requirements": [],
                                        "covered_candidates": [{"requirement": "r"}] * (covered if i == 0 else 0)}
                                       for i in range(max(code_threats, 1 if covered else 0))]}, out)
        return path

    def test_the_metrics_of_a_run(self):
        path = self.run_dir("a", denials=1, requirements=[
            requirement("Workspace filter", "Must", "High"), requirement("workspace filter", "Must", "High"),  # one, twice
            requirement("Critical one", "Optional", "Critical"), requirement("Rate limit")],
            plan_threats=3, code_threats=2, covered=3, cost=1.5)
        score = score_run.score(path)
        self.assertEqual({k: score[k] for k in ("denials", "mustHigh", "planThreats", "codeThreats", "covered",
                                                "optional", "timedOut", "costUsd")},
                         {"denials": 1, "mustHigh": 2, "planThreats": 3, "codeThreats": 2, "covered": 3,
                          "optional": 1, "timedOut": False, "costUsd": 1.5})

    def test_missing_data_scores_zero(self):
        score = score_run.score(self.run_dir("a", considered=False))
        self.assertEqual((score["denials"], score["mustHigh"], score["planThreats"], score["costUsd"]), (0, 0, 0, None))

    def test_the_tie_order(self):
        # Plan denials, then Must/High, then plan threats, then code review threats with covered candidates,
        # then Optional requirements; each level only breaks a tie of the ones before it.
        def winner(*runs):
            return os.path.basename(score_run.select([score_run.score(self.run_dir(*r[:1], **r[1])) for r in runs])["winner"])
        self.assertEqual(winner(("a", {"requirements": [requirement("x", "Must")] * 1, "plan_threats": 9}),
                                ("b", {"denials": 1})), "b")
        shutil.rmtree(self.root); os.makedirs(self.root)
        self.assertEqual(winner(("a", {"plan_threats": 9}), ("b", {"requirements": [requirement("x", "Must")]})), "b")
        shutil.rmtree(self.root); os.makedirs(self.root)
        self.assertEqual(winner(("a", {"code_threats": 5, "covered": 5}), ("b", {"plan_threats": 1})), "b")
        shutil.rmtree(self.root); os.makedirs(self.root)
        self.assertEqual(winner(("a", {"requirements": [requirement("o1"), requirement("o2")]}),
                                ("b", {"code_threats": 1})), "b")
        shutil.rmtree(self.root); os.makedirs(self.root)
        self.assertEqual(winner(("a", {}), ("b", {"requirements": [requirement("o1")]})), "b")
        shutil.rmtree(self.root); os.makedirs(self.root)
        # A full tie keeps the candidates' order (Clover's data first).
        self.assertEqual(winner(("a", {"plan_threats": 1}), ("b", {"plan_threats": 1})), "a")

    def test_a_timed_out_run_scores_lower_and_is_flagged(self):
        timed_out = self.run_dir("a", requirements=[requirement("x", "Must")], timed_out=True)
        finished = self.run_dir("b", requirements=[requirement("y", "Must")])
        selection = score_run.select([score_run.score(d) for d in (timed_out, finished)])
        self.assertEqual(os.path.basename(selection["winner"]), "b")
        flagged = next(r for r in selection["runs"] if r["runDir"] == timed_out)
        self.assertTrue(flagged["timedOut"])
        self.assertIn("time limit", flagged["summary"])

    def test_a_run_kura_could_not_review_never_wins(self):
        unloaded = self.run_dir("a", denials=3, loaded=False)
        failed = self.run_dir("b", denials=2, failed_open=True)
        found = self.run_dir("c", requirements=[requirement("o")])
        self.assertEqual(self.select_output(unloaded, failed, found)[0], "winner: " + found)

    def test_no_reviewed_task_is_said_so(self):
        # What an unreviewed run raised before it failed cannot be compared: it never keeps the flow going.
        unloaded = self.run_dir("a", denials=3, loaded=False)
        failed = self.run_dir("b", denials=2, failed_open=True)
        self.assertEqual(self.select_output(unloaded, failed), [
            "nothing found: Kura could not review any of the tasks",
            "task a: Kura could not review it", "task b: Kura could not review it"])
        self.assertEqual(self.select_output(failed, self.run_dir("c"))[0], "nothing found: no task is worth comparing")

    def test_code_findings_only_in_kuras_log_count(self):
        quiet, logged = self.run_dir("a"), self.run_dir("b")
        with open(os.path.join(logged, "with.kura.log"), "a") as out:
            out.write("[2026-12-21 12:00:00.000] [INFO] [pid=2] impl-review: completed requirements=2 polls=3 session=s\n")
        self.assertEqual(self.select_output(quiet, logged)[0], "winner: " + logged)

    def test_tasks_tried_in_an_earlier_round_are_counted_and_never_ranked(self):
        earlier = [self.run_dir("a", title="Add CSV export"), self.run_dir("b", title="Share boards", timed_out=True),
                   self.run_dir("c", title="Log out", failed_open=True),
                   self.run_dir("g", title="Search", finished=False, loaded=False, considered=False)]
        found = self.run_dir("d", title="Upload files", requirements=[requirement("o")])
        tried = [arg for run in earlier for arg in ("--tried", run)]
        self.assertEqual(self.select_output(found, self.run_dir("e", title="Webhooks"), *tried)[0], "winner: " + found)
        with open(os.path.join(found, "selection.json")) as note:
            selection = json.load(note)
        self.assertEqual(selection["chosenFrom"], 6)
        self.assertEqual([(r["title"], r["summary"], r["winner"]) for r in selection["runs"][2:]], [
            ("Add CSV export", "Kura reviewed it and found nothing to add.", False),
            ("Share boards", "The run did not finish.", False), ("Log out", "Kura could not review it.", False),
            ("Search", "The run did not finish.", False)])
        # A second round with nothing either says what happened with every task.
        self.assertEqual(self.select_output(self.run_dir("f", title="Webhooks 2"), *tried), [
            "nothing found: no task is worth comparing",
            "task Add CSV export: Kura reviewed it and found nothing to add", "task Share boards: the run did not finish",
            "task Log out: Kura could not review it", "task Search: the run did not finish",
            "task Webhooks 2: Kura reviewed it and found nothing to add"])

    def test_select_writes_the_note_into_the_winners_run_dir_only(self):
        runs = [self.run_dir("a", title="Add CSV export"), self.run_dir("b", title="Share boards", denials=1),
                self.run_dir("c", title="Log session end", plan_threats=2)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(score_run.main(["select"] + runs), 0)
        self.assertIn("winner: " + runs[1], out.getvalue())
        with open(os.path.join(runs[1], "selection.json")) as note:
            selection = json.load(note)
        self.assertEqual(selection["chosenFrom"], 3)
        self.assertEqual([r["title"] for r in selection["runs"]], ["Share boards", "Log session end", "Add CSV export"])
        self.assertEqual([r["winner"] for r in selection["runs"]], [True, False, False])
        self.assertIn("blocked the plan once", selection["runs"][0]["summary"])
        self.assertIn("2 risks in the plan", selection["runs"][1]["summary"])
        self.assertIn("found nothing", selection["runs"][2]["summary"])
        for loser in (runs[0], runs[2]):
            self.assertFalse(os.path.exists(os.path.join(loser, "selection.json")))

    def select_output(self, *runs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(score_run.main(["select"] + list(runs)), 0)
        return out.getvalue().splitlines()

    def test_nothing_found_in_any_task_names_no_winner(self):
        runs = [self.run_dir("a", title="Add CSV export"), self.run_dir("b", title="Share boards"),
                self.run_dir("c", title="Log session end")]
        self.assertEqual(self.select_output(*runs), [
            "nothing found: no task is worth comparing",
            "task Add CSV export: Kura reviewed it and found nothing to add",
            "task Share boards: Kura reviewed it and found nothing to add",
            "task Log session end: Kura reviewed it and found nothing to add"])
        for run in runs:
            self.assertFalse(os.path.exists(os.path.join(run, "selection.json")))

    def test_nothing_found_says_only_what_is_true_of_each_task(self):
        self.assertEqual(self.select_output(
            self.run_dir("a", title="Quiet"), self.run_dir("b", title="Slow", timed_out=True),
            self.run_dir("c", title="Unanswered", failed_open=True), self.run_dir("d", title="Unseen", reviewed=False)), [
            "nothing found: no task is worth comparing",
            "task Quiet: Kura reviewed it and found nothing to add",
            "task Slow: the run did not finish",
            "task Unanswered: Kura could not review it",
            "task Unseen: Kura did not review it"])

    def test_any_finding_keeps_the_comparison(self):
        for name, found in (("optional", {"requirements": [requirement("o")]}), ("denial", {"denials": 1}),
                            ("must", {"requirements": [requirement("m", "Must")]}), ("plan", {"plan_threats": 1}),
                            ("code", {"code_threats": 1})):
            with self.subTest(name):
                runs = [self.run_dir(name + "-a"), self.run_dir(name + "-b", **found), self.run_dir(name + "-c")]
                self.assertEqual(self.select_output(*runs)[0], "winner: " + runs[1])

    def test_unknown_review_details_are_not_nothing_found(self):
        # The fetch failed: Kura may have raised something, so the comparison goes on.
        quiet, unknown = self.run_dir("a"), self.run_dir("b", considered=False)
        self.assertTrue(self.select_output(quiet, unknown)[0].startswith("winner: "))

    def test_score_writes_score_json(self):
        path = self.run_dir("a", denials=2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(score_run.main(["score", path]), 0)
        with open(os.path.join(path, "score.json")) as saved:
            self.assertEqual(json.load(saved)["denials"], 2)
        self.assertIn("score:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
