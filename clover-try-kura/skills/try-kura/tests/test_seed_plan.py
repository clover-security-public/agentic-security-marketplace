import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")

_spec = importlib.util.spec_from_file_location("seed_plan", os.path.join(SCRIPTS, "seed_plan.py"))
seed_plan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_plan)

TASK_MD = "# Task: Login\n\nbuild a login form\n\n## How to work\n\nYou are working unattended.\n\n1. Plan first.\n"


class BuildPromptTest(unittest.TestCase):
    def test_fence_is_longer_than_any_backtick_run_in_the_plan(self):
        self.assertEqual(seed_plan.fence_for("no code"), "````")
        self.assertEqual(seed_plan.fence_for("```js\nx\n```"), "````")
        self.assertEqual(seed_plan.fence_for("`````"), "``````")

    def test_task_section_drops_the_baseline_how_to_work(self):
        self.assertEqual(seed_plan.task_section(TASK_MD), "# Task: Login\n\nbuild a login form")
        self.assertEqual(seed_plan.task_section("## How to work in the task\n" + TASK_MD).count("## How to work\n"), 0)

    def test_full_prompt_carries_the_plan_then_how_to_work(self):
        prompt = seed_plan.build_prompt(TASK_MD, "# Plan\n1. Add form.\n", "full", ".try-kura/plans")

        self.assertTrue(prompt.startswith("# Task: Login\n\nbuild a login form\n\n## The plan to start from\n"))
        self.assertIn("\n````markdown\n# Plan\n1. Add form.\n````\n", prompt)
        self.assertIn("write it UNCHANGED as Markdown to `.try-kura/plans/plan.md`", prompt)
        self.assertNotIn("Plan first", prompt)
        self.assertLess(prompt.index("````\n\n## How to work"), prompt.index("Implement the accepted plan"))
        # The runs never commit: the comparison reads each worktree against the base commit.
        self.assertNotIn("git commit", prompt)
        self.assertIn("Do not commit", prompt)

    def test_plan_mode_prompt_writes_to_the_plan_mode_file(self):
        prompt = seed_plan.build_prompt(TASK_MD, "# Plan\n", "plan", ".try-kura/plans")

        self.assertIn("your plan file (plan mode names it; it is in `.try-kura/plans/`)", prompt)
        self.assertNotIn("git commit", prompt)


class PickPlanTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp(prefix="try-kura-seed-")
        os.makedirs(os.path.join(self.run_dir, "plans", "without"))

    def tearDown(self):
        shutil.rmtree(self.run_dir, ignore_errors=True)

    def write(self, name, mtime):
        path = os.path.join(self.run_dir, "plans", "without", name)
        with open(path, "w") as plan_file:
            plan_file.write(name)
        os.utime(path, (mtime, mtime))

    def test_plan_md_wins_then_the_newest_plan_and_never_a_sidecar(self):
        now = time.time()
        self.write("old.md", now - 100)
        self.write("new.md", now - 10)
        self.write("new.clover-requirements.md", now)
        files = seed_plan.plan_files(self.run_dir, "without")

        self.assertEqual(files, ["plans/without/new.md", "plans/without/old.md"])
        self.assertEqual(seed_plan.pick_plan(self.run_dir, files), "plans/without/new.md")
        self.write("plan.md", now - 1000)
        self.assertEqual(seed_plan.pick_plan(self.run_dir, seed_plan.plan_files(self.run_dir, "without")), "plans/without/plan.md")

    def test_no_plan(self):
        self.assertIsNone(seed_plan.pick_plan(self.run_dir, seed_plan.plan_files(self.run_dir, "without")))


class OriginalPlanSeedTest(unittest.TestCase):
    """The Kura run is seeded with the baseline's ORIGINAL plan: the first plan version its transcript shows it
    wrote, even when it edited the plan file later (the file only holds the final version)."""

    PLAN = "/w/without/.try-kura/plans/plan.md"
    V1 = "# Plan\n1. Add form.\n"
    V3 = "# Plan\n1. Add form.\n2. Add tests.\n3. Add rate limit.\n"

    def setUp(self):
        self.run_dir = tempfile.mkdtemp(prefix="try-kura-seed-")
        os.makedirs(os.path.join(self.run_dir, "plans", "without"))
        os.makedirs(os.path.join(self.run_dir, ".runner"))
        with open(os.path.join(self.run_dir, "task.md"), "w") as task_file:
            task_file.write(TASK_MD)
        with open(os.path.join(self.run_dir, "plans", "without", "plan.md"), "w") as final_file:
            final_file.write(self.V3)
        self.config(interactive=False)

    def tearDown(self):
        shutil.rmtree(self.run_dir, ignore_errors=True)

    def config(self, interactive):
        with open(os.path.join(self.run_dir, ".runner", "config.json"), "w") as config_file:
            json.dump({"interactive": "true" if interactive else "false"}, config_file)

    def transcript(self, events):
        with open(os.path.join(self.run_dir, "without.jsonl"), "w") as stream:
            for event in events:
                stream.write(json.dumps(event) + "\n")

    @staticmethod
    def use(tool_id, name, tool_input):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}]}}

    @staticmethod
    def result(tool_id, is_error=False):
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok",
                                                         "is_error": is_error}]}}

    def self_edited(self):
        return [self.use("w1", "Write", {"file_path": self.PLAN, "content": self.V1}), self.result("w1"),
                self.use("e1", "Edit", {"file_path": self.PLAN, "old_string": "1. Add form.\n",
                                        "new_string": "1. Add form.\n2. Add tests.\n"}), self.result("e1"),
                self.use("e2", "Edit", {"file_path": self.PLAN, "old_string": "2. Add tests.\n",
                                        "new_string": "2. Add tests.\n3. Add rate limit.\n"}), self.result("e2")]

    def seed(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = seed_plan.main([self.run_dir, ".try-kura/plans", "full"])
        read = lambda *parts: open(os.path.join(self.run_dir, *parts)).read()
        return code, read(".runner", "with.seededFrom").strip(), read(".runner", "with.seedSource").strip(), \
            read("with.task.md"), err.getvalue()

    def test_seed_is_the_first_write_even_after_self_edits(self):
        self.transcript(self.self_edited())
        code, source, how, prompt, err = self.seed()

        self.assertEqual(code, 0)
        self.assertEqual((source, how), ("plans/seed/plan.md", "transcript"))
        self.assertEqual(open(os.path.join(self.run_dir, "plans", "seed", "plan.md")).read(), self.V1)
        self.assertIn("````markdown\n# Plan\n1. Add form.\n````", prompt)
        self.assertNotIn("Add rate limit", prompt)
        self.assertEqual(err, "")

    def test_interactive_transcript_is_read_too(self):
        self.config(interactive=True)
        entries = [{"sessionId": "s", "timestamp": "2026-12-08T10:00:00Z", **event} for event in
                   [{"type": "user", "message": {"role": "user", "content": "task"}}] + self.self_edited()]
        self.transcript(entries)
        code, source, how, prompt, _ = self.seed()

        self.assertEqual((code, source, how), (0, "plans/seed/plan.md", "transcript"))
        self.assertNotIn("Add rate limit", prompt)

    def test_a_write_that_failed_is_not_the_original(self):
        self.transcript([self.use("w0", "Write", {"file_path": self.PLAN, "content": "# Broken\n"}), self.result("w0", True)]
                        + self.self_edited())
        _, _, _, prompt, _ = self.seed()

        self.assertNotIn("Broken", prompt)
        self.assertIn("1. Add form.", prompt)

    def test_without_a_transcript_plan_it_falls_back_to_the_final_file_and_says_so(self):
        code, source, how, prompt, err = self.seed()

        self.assertEqual((code, source, how), (0, "plans/seed/plan.md", "final_file"))
        self.assertIn("Add rate limit", prompt)
        self.assertIn("final plan", err)
        # A copy: finish refreshes plans/without from the worktree, the seed must stay what the Kura run got.
        self.assertEqual(open(os.path.join(self.run_dir, "plans", "seed", "plan.md")).read(), self.V3)

    def test_a_final_plan_symlinked_out_of_the_archive_is_not_read(self):
        outside = os.path.join(self.run_dir, "secret.txt")
        with open(outside, "w") as secret:
            secret.write("TOP SECRET\n")
        final = os.path.join(self.run_dir, "plans", "without", "plan.md")
        os.remove(final)
        os.symlink(outside, final)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = seed_plan.main([self.run_dir, ".try-kura/plans", "full"])

        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "with.task.md")))


if __name__ == "__main__":
    unittest.main()
