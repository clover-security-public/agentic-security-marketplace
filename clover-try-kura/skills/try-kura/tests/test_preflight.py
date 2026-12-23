"""preflight.py and preflight.sh: the three checks, each passing and failing. No network: requests are faked."""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
sys.path.insert(0, SCRIPTS)

import preflight  # noqa: E402


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="try-kura-preflight-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp]))

    def test_python(self):
        self.assertEqual(preflight.check_python((3, 12, 1)), (True, "python3 3.12.1"))
        self.assertEqual(preflight.check_python((3, 8, 10)),
                         (False, "python3 3.8.10 is too old \u2192 install Python 3.9 or newer"))

    def test_claude(self):
        with unittest.mock.patch.object(preflight.shutil, "which", lambda tool: "/bin/" + tool):
            self.assertEqual(preflight.check_claude(), (True, "claude"))
        with unittest.mock.patch.object(preflight.shutil, "which", lambda tool: None):
            ok, line = preflight.check_claude()
        self.assertFalse(ok)
        self.assertTrue(line.startswith("claude not found \u2192"), line)

    def test_git_and_repository(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        self.assertEqual(preflight.check_git(repo), (True, "git, in a git repository"))
        ok, line = preflight.check_git(self.tmp)
        self.assertFalse(ok)
        self.assertTrue(line.startswith("not a git repository \u2192"), line)
        with unittest.mock.patch.object(preflight.shutil, "which", lambda tool: None):
            self.assertEqual(preflight.check_git(repo), (False, "git not found \u2192 install git"))

    def test_main_stops_on_any_failure(self):
        with unittest.mock.patch.object(preflight, "check_claude", lambda: (False, "claude not found \u2192 x")), \
                unittest.mock.patch("builtins.print") as printed:
            self.assertEqual(preflight.main(), 1)
        self.assertIn(unittest.mock.call("\u2717 claude not found \u2192 x"), printed.call_args_list)


class WrapperTest(unittest.TestCase):
    """preflight.sh: python3 must run before preflight.py can."""

    def setUp(self):
        self.bin = tempfile.mkdtemp(prefix="try-kura-preflight-bin-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.bin]))

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path

    def run_wrapper(self, **env):
        base = {"PATH": self.bin + ":/usr/bin:/bin", "HOME": self.bin}
        base.update(env)
        return subprocess.run(["/bin/bash", os.path.join(SCRIPTS, "preflight.sh")], env=base,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)

    def test_python3_that_does_not_run(self):
        self.tool("python3", "exit 1")
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.decode(), "\u2717 python3 does not run \u2192 reinstall Python 3.9 or newer\n")

    def test_the_macos_placeholder_is_never_run(self):
        python = self.tool("python3", "touch \"$HOME/ran\"; exit 1")
        self.tool("uname", "echo Darwin")
        self.tool("xcode-select", "exit 2")
        result = self.run_wrapper(TRY_KURA_STUB_PYTHON=python)
        self.assertEqual(result.returncode, 1)
        self.assertIn("python3 is the macOS placeholder", result.stdout.decode())
        self.assertFalse(os.path.exists(os.path.join(self.bin, "ran")))

    def test_a_working_python3_runs_the_checks(self):
        self.tool("python3", "[ \"$1\" = -c ] && exit 0; echo checks ran: \"$1\"")
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.decode().startswith("checks ran: "), result.stdout)
        self.assertTrue(result.stdout.decode().strip().endswith("preflight.py"))


if __name__ == "__main__":
    unittest.main()
