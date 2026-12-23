"""Tests for scripts/user_memory.py: the user's own memory files (~/.claude/CLAUDE.md, what it
@-imports, ~/.claude/rules) that each run's claudeMdExcludes keeps out, without touching them."""
import os
import shutil
import sys
import tempfile
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import user_memory  # noqa: E402


class ExcludesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.home = os.path.join(self.tmp, "home")
        self.config = os.path.join(self.home, ".claude")
        os.makedirs(self.config)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, path, text=""):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as out:
            out.write(text)
        return path

    def test_the_memory_file_and_rules_are_excluded_even_when_absent(self):
        # Nothing on disk yet: the runs still exclude where Claude Code would look.
        excludes = user_memory.excludes(self.config, self.home)

        self.assertIn(os.path.join(self.config, "CLAUDE.md"), excludes)
        self.assertIn(os.path.join(self.config, "rules", "**"), excludes)

    def test_imports_are_excluded_recursively(self):
        notes = self.write(os.path.join(self.home, "notes", "style.md"), "deeper: @./more.md\n")
        more = self.write(os.path.join(self.home, "notes", "more.md"), "")
        absolute = self.write(os.path.join(self.tmp, "abs.md"), "")
        local = self.write(os.path.join(self.config, "local.md"), "")
        self.write(os.path.join(self.config, "CLAUDE.md"),
                   "Rules\n@~/notes/style.md and @%s\nsee @local.md\n```\n@not/an/import.md\n```\n"
                   "an email a@b.com is not one\n" % absolute)

        excludes = user_memory.excludes(self.config, self.home)

        for path in (notes, more, absolute, local):
            self.assertIn(path, excludes)
        self.assertFalse(any("not/an/import" in e for e in excludes))
        self.assertFalse(any("b.com" in e for e in excludes))

    def test_a_symlinked_memory_file_is_excluded_by_both_paths(self):
        real = self.write(os.path.join(self.tmp, "dotfiles", "CLAUDE.md"), "")
        os.symlink(real, os.path.join(self.config, "CLAUDE.md"))

        excludes = user_memory.excludes(self.config, self.home)

        self.assertIn(os.path.join(self.config, "CLAUDE.md"), excludes)
        self.assertIn(real, excludes)

    def test_an_import_cycle_ends(self):
        self.write(os.path.join(self.config, "CLAUDE.md"), "@a.md\n")
        self.write(os.path.join(self.config, "a.md"), "@CLAUDE.md\n")

        self.assertIn(os.path.join(self.config, "a.md"), user_memory.excludes(self.config, self.home))

    def test_the_file_is_never_changed(self):
        path = self.write(os.path.join(self.config, "CLAUDE.md"), "keep me\n")
        before = os.stat(path).st_mtime_ns

        user_memory.excludes(self.config, self.home)

        with open(path) as text:
            self.assertEqual(text.read(), "keep me\n")
        self.assertEqual(os.stat(path).st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
