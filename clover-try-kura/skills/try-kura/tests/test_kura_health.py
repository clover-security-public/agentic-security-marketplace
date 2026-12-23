"""Tests for scripts/kura_health.py: the preflight that asks Kura's own binary whether Clover answers,
before the Kura run starts. A fake binary stands in for the plugin's clover-hook."""
import contextlib
import io
import os
import shutil
import stat
import sys
import tempfile
import unittest
import unittest.mock

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import kura_health  # noqa: E402


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, "clover-clover-security")
        os.makedirs(os.path.join(self.data, "bin"))
        self.calls = os.path.join(self.tmp, "calls")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def binary(self, *answers):
        """A fake clover-hook: the Nth call prints answers[N] (the last one repeats) and logs its args and env."""
        script = os.path.join(self.data, "bin", "clover-hook")
        with open(os.path.join(self.data, "env.sh"), "w") as env:
            env.write("export CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=s3cret-value\n")
        lines = ["#!/bin/bash", 'n=$(cat "%s" 2>/dev/null | wc -l | tr -d " ")' % self.calls,
                 'echo "$* data=$CLAUDE_PLUGIN_DATA secret=${CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET:+set}" >> "%s"'
                 % self.calls, "cat > /dev/null", "case $n in"]
        for index, answer in enumerate(answers):
            pattern = str(index) if index < len(answers) - 1 else "*"
            lines.append("  %s) %s ;;" % (pattern, answer))
        lines.append("esac")
        with open(script, "w") as out:
            out.write("\n".join(lines) + "\n")
        os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR)

    def check(self, *dirs, waits=(0, 0)):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = kura_health.check(list(dirs) or [self.data], waits=waits, sleep=lambda seconds: None)
        return code, out.getvalue(), err.getvalue()

    def call_lines(self):
        with open(self.calls) as calls:
            return calls.read().splitlines()

    def test_a_backend_that_answers_passes_through_the_plugins_own_check(self):
        self.binary("""echo '{"ok":true,"stage":"complete","message":"authentication and Clover backend write succeeded"}'""")

        code, out, _ = self.check()

        self.assertEqual(code, 0)
        self.assertEqual(out, "kura preflight: ok\n")
        # The plugin's install check, with its own data dir and credentials file: the skill reads no secret.
        self.assertEqual(self.call_lines(), ["codex-doctor data=%s secret=set" % self.data])

    def test_the_check_never_reaches_codex_workspace_credentials(self):
        # codex-doctor falls back to $CODEX_HOME's workspace credentials when the env has none: that would post
        # the check to the Codex tenant. The check runs with an empty CODEX_HOME of its own.
        script = os.path.join(self.data, "bin", "clover-hook")
        seen = os.path.join(self.tmp, "codex-home")
        with open(script, "w") as out:
            out.write('#!/bin/bash\ncat > /dev/null\n{ echo "$CODEX_HOME"; ls -A "$CODEX_HOME" | wc -l | tr -d " "; } > "%s"\n'
                      'echo \'{"ok":true,"stage":"complete","message":"ok"}\'\n' % seen)
        os.chmod(script, 0o755)

        with unittest.mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "real-codex")}):
            code, _, _ = self.check()

        with open(seen) as seen_file:
            home, entries = seen_file.read().split()
        self.assertEqual(code, 0)
        self.assertNotEqual(home, os.path.join(self.tmp, "real-codex"))
        self.assertNotIn(".codex", home)
        self.assertEqual(entries, "0")
        self.assertFalse(os.path.exists(home))  # removed after the check

    def test_a_backend_that_does_not_answer_is_retried_then_refused(self):
        self.binary("""echo '{"ok":false,"stage":"backend_write","message":"clover backend did not answer (skipped: no answer within the last 1m0s)"}'""")

        code, out, err = self.check(waits=(0, 0))

        self.assertEqual(code, kura_health.EXIT_NOT_ANSWERING)
        self.assertEqual(len(self.call_lines()), 3)  # the first try and one per wait
        self.assertEqual(out, "kura preflight: failed: the Clover backend did not answer\n")
        self.assertIn("retrying", err)

    def test_a_backend_that_comes_back_passes(self):
        self.binary("""echo '{"ok":false,"stage":"backend_write","message":"context deadline exceeded"}'""",
                    """echo '{"ok":true,"stage":"complete","message":"ok"}'""")

        code, out, _ = self.check()

        self.assertEqual((code, out), (0, "kura preflight: ok\n"))
        self.assertEqual(len(self.call_lines()), 2)

    def test_a_sign_in_failure_does_not_block_and_no_message_is_echoed(self):
        # The saved env.sh is refreshed only when a session starts, and credentials kept in the settings' env
        # never reach this check: a sign-in failure here says nothing about the session, so it never blocks.
        self.binary("""echo '{"ok":false,"stage":"authentication","message":"auth returned 401: invalid_client client_secret=s3cret-value"}'""")

        code, out, err = self.check()

        self.assertEqual(code, 0)
        self.assertIn("kura preflight: skipped (Kura could not sign in with its saved credentials", out)
        self.assertEqual(len(self.call_lines()), 1)
        self.assertNotIn("s3cret", out + err)

    def test_missing_saved_credentials_do_not_block(self):
        self.binary("""echo '{"ok":false,"stage":"authentication","message":"missing client_id or client_secret (client_id: , client_secret: )"}'""")

        self.assertEqual(self.check()[0], 0)

    def test_a_token_service_outage_is_retried_not_skipped(self):
        # auth.go: a 5xx, a failed request or a bad answer from the token service is an outage, not stale credentials.
        for message in ("auth returned 503: upstream unavailable", "auth request failed: EOF", "auth parse error: x",
                        "auth response has no access token"):
            with self.subTest(message=message):
                if os.path.exists(self.calls):
                    os.remove(self.calls)
                self.binary("""echo '{"ok":false,"stage":"authentication","message":"%s"}'""" % message)

                code, out, _ = self.check()

                self.assertEqual(code, kura_health.EXIT_NOT_ANSWERING)
                self.assertEqual(len(self.call_lines()), 3)

    def test_an_auth_host_that_does_not_answer_still_blocks(self):
        self.binary("""echo '{"ok":false,"stage":"authentication","message":"clover backend did not answer"}'""")

        code, out, _ = self.check()

        self.assertEqual((code, out), (kura_health.EXIT_NOT_ANSWERING,
                                       "kura preflight: failed: the Clover backend did not answer\n"))

    def test_a_binary_without_the_check_does_not_block(self):
        # An older Kura binary: "Unknown command", exit 1, nothing on stdout.
        self.binary("echo 'Unknown command: codex-doctor' >&2; exit 1")

        code, out, _ = self.check()

        self.assertEqual(code, 0)
        self.assertIn("kura preflight: skipped", out)

    def test_no_deployed_binary_does_not_block(self):
        code, out, _ = self.check(os.path.join(self.tmp, "missing"))

        self.assertEqual(code, 0)
        self.assertIn("kura preflight: skipped", out)

    def test_the_first_data_dir_with_a_binary_is_checked(self):
        self.binary("""echo '{"ok":true,"stage":"complete","message":"ok"}'""")

        code, _, _ = self.check(os.path.join(self.tmp, "missing"), self.data)

        self.assertEqual(code, 0)
        self.assertEqual(len(self.call_lines()), 1)


if __name__ == "__main__":
    unittest.main()
