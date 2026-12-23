import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "scripts", "timestamp_lines.py")


def alive(pid):
    """Whether pid is a live process (a zombie counts as gone)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE).stdout.decode().strip()
    return bool(state) and not state.startswith("Z")


def kill_quietly(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class TimestampLinesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="try-kura-timing-")
        self.out = os.path.join(self.tmp, "run.jsonl")
        self.timing = os.path.join(self.tmp, "run.timing.tsv")

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def start(self, script):
        return subprocess.Popen([sys.executable, SCRIPT, self.out, self.timing, "--", sys.executable, "-c", script],
                                stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def rows(self):
        with open(self.timing) as timing:
            return [tuple(int(value) for value in row.split("\t")) for row in timing.read().splitlines()]

    def test_copies_stdout_byte_for_byte_with_one_row_per_line(self):
        printed = b'{"a": 1}\n\n{"b": "caf\xc3\xa9"}\r\n\xff not utf-8\n{"partial": true}'
        script = "import sys, time\nfor part in %r.split(b'\\n', 2):\n    sys.stdout.buffer.write(part + b'\\n' if part != %r.split(b'\\n', 2)[-1] else part)\n    sys.stdout.flush()\n    time.sleep(0.2)\n" % (printed, printed)

        code = self.start(script).wait(timeout=30)

        with open(self.out, "rb") as out:
            self.assertEqual(out.read(), printed)
        rows = self.rows()
        self.assertEqual([index for index, _ in rows], [0, 1, 2, 3, 4])
        times = [ms for _, ms in rows]
        self.assertEqual(times, sorted(times))
        self.assertGreaterEqual(times[2] - times[0], 300)
        self.assertEqual(code, 0)

    def test_exit_code_is_the_commands(self):
        self.assertEqual(self.start("import sys; print('x'); sys.exit(7)").wait(timeout=30), 7)

    def test_a_signal_reaches_the_command_and_its_output_is_kept(self):
        child = self.start("import time\nprint('started', flush=True)\ntime.sleep(30)\n")
        deadline = time.time() + 10
        while time.time() < deadline and not (os.path.exists(self.out) and os.path.getsize(self.out)):
            time.sleep(0.05)

        child.send_signal(signal.SIGTERM)
        code = child.wait(timeout=10)

        self.assertEqual(code, 128 + signal.SIGTERM)
        with open(self.out, "rb") as out:
            self.assertEqual(out.read(), b"started\n")
        self.assertEqual(len(self.rows()), 1)

    def test_a_grandchild_holding_stdout_does_not_keep_it_running(self):
        script = ("import subprocess, sys\nprint('a', flush=True)\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\nprint('b', flush=True)\n")
        started = time.time()

        code = self.start(script).wait(timeout=20)

        self.assertLess(time.time() - started, 15)
        self.assertEqual(code, 0)
        with open(self.out, "rb") as out:
            self.assertEqual(out.read(), b"a\nb\n")

    def wait_for_output(self):
        deadline = time.time() + 10
        while time.time() < deadline and not (os.path.exists(self.out) and os.path.getsize(self.out)):
            time.sleep(0.05)

    def test_the_command_runs_in_its_own_process_group(self):
        code = self.start("import os\nprint(os.getpid(), os.getpgid(0), os.getsid(0))\n").wait(timeout=30)

        with open(self.out) as out:
            pid, pgid, sid = (int(value) for value in out.read().split())
        self.assertEqual(code, 0)
        self.assertEqual(pgid, pid)
        self.assertEqual(sid, pid)
        self.assertNotEqual(pgid, os.getpgid(0))

    def test_a_signal_reaches_the_whole_group_and_a_child_ignoring_it_is_killed(self):
        pid_file = os.path.join(self.tmp, "stubborn.pid")
        script = ("import signal, subprocess, sys, time\n"
                  "stubborn = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],"
                  " stdout=subprocess.DEVNULL)\n"
                  "with open(%r, 'w') as f: f.write(str(stubborn.pid))\n"
                  "print('started', flush=True)\ntime.sleep(30)\n" % pid_file)
        child = self.start(script)
        self.wait_for_output()
        with open(pid_file) as pids:
            stubborn = int(pids.read())
        self.addCleanup(kill_quietly, stubborn)

        child.send_signal(signal.SIGTERM)
        code = child.wait(timeout=10)

        self.assertEqual(code, 128 + signal.SIGTERM)
        deadline = time.time() + 10
        while time.time() < deadline and alive(stubborn):
            time.sleep(0.1)
        self.assertFalse(alive(stubborn), "a child that ignores SIGTERM outlived the stop")
        with open(self.out, "rb") as out:
            self.assertEqual(out.read(), b"started\n")

    def test_usage_error(self):
        result = subprocess.run([sys.executable, SCRIPT, self.out], stderr=subprocess.PIPE)

        self.assertEqual(result.returncode, 2)
        self.assertIn(b"usage", result.stderr)


if __name__ == "__main__":
    unittest.main()
