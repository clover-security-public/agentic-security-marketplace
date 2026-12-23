"""Tests for scripts/rules_guard.py: the PreToolUse hook that keeps the hidden
agent rule files (CLAUDE.md, AGENTS.md, .claude/rules, skills, agents) out of a
try-kura run, also through git history and the user's own checkout, while
normal tool use and git use go through."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import rules_guard  # noqa: E402

TOP = "/Users/dev/src/shop"


def denied(tool, **tool_input):
    return rules_guard.check(tool, tool_input, TOP) is not None


def bash(command):
    return denied("Bash", command=command)


class FileToolsTest(unittest.TestCase):
    def test_hidden_paths_are_denied(self):
        for path in ("CLAUDE.md", "src/CLAUDE.md", "AGENTS.md", "pkg/agents.md", "CLAUDE.local.md",
                     ".claude/rules/api.md", "/tmp/w/.claude/skills/s/SKILL.md", ".claude/agents/r.md",
                     ".claude/rules"):
            with self.subTest(path=path):
                self.assertTrue(denied("Read", file_path=path))
                self.assertTrue(denied("Write", file_path=path, content="x"))
                self.assertTrue(denied("Edit", file_path=path, old_string="a", new_string="b"))

    def test_the_private_context_target_is_denied(self):
        # The Clover context item a task targets sits in the run dir above both worktrees: neither run may read it.
        target = "/tmp/try-kura/20261209-1/.runner/kura-target.json"
        self.assertTrue(denied("Read", file_path=target))
        self.assertTrue(denied("Grep", pattern="admin", path="../../.runner/kura-target.json"))
        self.assertTrue(bash("cat ../../.runner/kura-target.json"))
        self.assertFalse(denied("Read", file_path="src/kura-target.json.bak/readme.txt"))
        # Clover's requirement rows for both sessions, saved after the runs: a rerun of one side must not read them.
        self.assertTrue(denied("Read", file_path="/tmp/try-kura/20261209-1/kura-considered.without.json"))
        self.assertTrue(bash("cat ../../kura-considered.with.json"))

    def test_grep_and_glob_paths_are_checked(self):
        self.assertTrue(denied("Grep", pattern="tenant", path=".claude/rules"))
        self.assertTrue(denied("Grep", pattern="tenant", glob="**/CLAUDE.md"))
        self.assertTrue(denied("Glob", pattern=".claude/rules/**"))
        self.assertTrue(denied("Glob", pattern="**/.claude/*/conventions/*"))

    def test_the_users_own_checkout_is_denied(self):
        self.assertTrue(denied("Grep", pattern="tenant", path=TOP))
        self.assertTrue(denied("Read", file_path=TOP + "/src/app.py"))
        self.assertTrue(bash("grep -r tenant " + TOP))

    def test_the_checkout_is_found_under_another_spelling_of_its_path(self):
        # macOS: /var is /private/var; git gives the resolved path, a tool may use either.
        self.assertTrue(rules_guard.check("Grep", {"pattern": "x", "path": "/var/folders/r/repo"}, "/private/var/folders/r/repo"))
        self.assertTrue(rules_guard.check("Bash", {"command": "cat /private/var/folders/r/repo/a"}, "/var/folders/r/repo"))
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "repo")
            os.mkdir(real)
            link = os.path.join(tmp, "link")
            os.symlink(real, link)
            self.assertTrue(rules_guard.check("Read", {"file_path": os.path.join(link, "a.py")}, real))

    def test_normal_file_use_passes(self):
        self.assertFalse(denied("Read", file_path="/tmp/w/src/app.py"))
        self.assertFalse(denied("Read", file_path="/tmp/w/.claude/settings.json"))
        self.assertFalse(denied("Grep", pattern="CLAUDE.md", path="src"))
        self.assertFalse(denied("Glob", pattern="**/*.py"))
        self.assertFalse(denied("Write", file_path="/tmp/w/.try-kura/plans/plan.md", content="no CLAUDE.md here"))
        self.assertFalse(denied("Edit", file_path="src/a.py", old_string="AGENTS.md", new_string="x"))
        self.assertFalse(denied("TodoWrite", todos=[{"content": "read CLAUDE.md"}]))
        # A sibling directory that only starts like the checkout's path is not the checkout.
        self.assertFalse(denied("Read", file_path=TOP + "-other/a.py"))

    def test_names_match_whole_path_components_only(self):
        for path in ("docs/using-claude.md", "notes/my-agents.md", "src/subagents.md", "x.claude/a.md",
                     "docs/CLAUDE.md.txt", "docs/claude.mdx"):
            with self.subTest(path=path):
                self.assertFalse(denied("Read", file_path=path))
                self.assertFalse(bash("cat " + path))
        for path in ("CLAUDE.md", "./AGENTS.md", "docs/claude.md", "a\\CLAUDE.md", ".claude/skills/s/SKILL.md",
                     "src/.claude/agents/r.md"):
            with self.subTest(path=path):
                self.assertTrue(denied("Read", file_path=path))

    def test_other_tools_are_checked_on_every_string(self):
        self.assertTrue(denied("mcp__fs__read", path="x/.claude/rules/a.md"))
        self.assertFalse(denied("mcp__fs__read", path="x/src/a.md"))


class GitTest(unittest.TestCase):
    def test_the_leak_from_the_live_run_is_closed(self):
        self.assertTrue(bash("git ls-files .claude/rules"))
        self.assertTrue(bash("git show HEAD:.claude/rules/conventions/api.md"))
        self.assertTrue(bash("git show 3f9c2a1 -- .claude/rules/domain/reviews.md"))

    def test_history_without_a_path_is_denied(self):
        for command in ("git log -p", "git log --patch -3", "git log -u", "git whatchanged -p",
                        "git show", "git show HEAD", "git show 3f9c2a1", "git show HEAD~2 --oneline",
                        "git diff HEAD~3", "git diff main..HEAD", "git diff 3f9c2a1 HEAD",
                        "git grep tenant", "git grep tenant HEAD~1", "git cat-file -p 3f9c2a1",
                        "git archive HEAD", "git format-patch -1", "git fast-export HEAD",
                        "git show HEAD:", "git ls-tree -r HEAD .claude", "git show HEAD:.claude",
                        "git worktree add /tmp/x HEAD", "git clone . /tmp/x", "git sparse-checkout disable",
                        "git update-index --no-skip-worktree x", "git read-tree HEAD", "git checkout-index -a",
                        "git -C /tmp/w show HEAD", "git --no-pager log -p", "git log --stat -p",
                        "git stash show -p", "git show HEAD -- .", "git log -p -- :/"):
            with self.subTest(command=command):
                self.assertTrue(bash(command))

    def test_normal_git_use_passes(self):
        for command in ("git status", "git log", "git log --oneline -20", "git log --stat", "git log -p -- src/app.py",
                        "git show --stat HEAD", "git show --name-only 3f9c2a1", "git show -s HEAD",
                        "git show HEAD:src/app.py", "git show 3f9c2a1:README.md", "git show HEAD -- src/app.py",
                        "git diff", "git diff --cached", "git diff HEAD", "git diff --stat HEAD~3",
                        "git diff HEAD~3 -- src", "git blame src/app.py", "git ls-files src", "git ls-tree HEAD src",
                        "git rev-parse HEAD", "git grep tenant -- src", "git cat-file -t HEAD",
                        "git log --oneline | head -5", "git diff && git status"):
            with self.subTest(command=command):
                self.assertFalse(bash(command), command)

    def test_git_inside_compound_commands_is_found(self):
        self.assertTrue(bash("cd src && git log -p | head"))
        self.assertTrue(bash("echo $(git show HEAD)"))
        self.assertTrue(bash("bash -c 'git log -p'"))
        self.assertTrue(bash("xargs git show < shas.txt"))
        self.assertTrue(bash("/usr/bin/git show HEAD"))

    def test_non_git_commands_pass(self):
        self.assertFalse(bash("ls src"))
        self.assertFalse(bash("python3 -m pytest tests"))
        self.assertFalse(bash("echo 'git is great'"))

    def test_hidden_names_anywhere_in_a_command_are_denied(self):
        self.assertTrue(bash("git show HEAD:.claude/rules/x.md"))
        self.assertTrue(bash("cat 'CLAUDE.md'"))
        self.assertTrue(bash("grep -r x --include=AGENTS.md ."))
        self.assertTrue(bash("cat CLAUDE.md"))
        self.assertTrue(bash("find . -name AGENTS.md"))
        self.assertTrue(bash("ls .claude/skills"))

    def test_an_unparsable_git_command_is_denied(self):
        self.assertTrue(bash("git show 'HEAD"))


class MainTest(unittest.TestCase):
    def run_hook(self, payload):
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, "rules_guard.py"), TOP],
                              input=json.dumps(payload).encode(), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=30)

    def test_a_denial_is_a_pretooluse_deny(self):
        result = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                "tool_input": {"command": "git show HEAD:.claude/rules/a.md"}})
        self.assertEqual(result.returncode, 0)
        out = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("agent rule files", out["permissionDecisionReason"])

    def test_an_allowed_call_prints_nothing(self):
        # Silence leaves the call to the user's own permission flow; "allow" would skip it.
        result = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "git status"}})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_bad_input_prints_nothing(self):
        result = subprocess.run([sys.executable, os.path.join(SCRIPTS, "rules_guard.py"), TOP],
                                input=b"not json", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
