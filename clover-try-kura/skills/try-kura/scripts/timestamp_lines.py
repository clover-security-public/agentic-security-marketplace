#!/usr/bin/env python3
"""Runs a command, copies its stdout unchanged to a file and notes when each line arrived.

Usage: timestamp_lines.py <out> <timing> -- <command> [args...]

<out> gets the command's stdout byte for byte. <timing> gets one
"<line index>\t<epoch ms>" row per line of it: 0-based, split on \n, a last
line without one included. Both are flushed per line, so a reader can follow
them while the command runs. stdin and stderr pass through.

Exits with the command's exit code, or 128+N when signal N ended it. The
command runs in its own session, so its process group is the command and
everything it starts. SIGTERM, SIGINT and SIGHUP are passed on to that whole
group; once one was and the command has exited, whatever is left of the group
(a child that ignored the signal) is killed. The copy goes on until its
stdout closes, so nothing it printed before it stopped is lost. A process the
command left behind can hold its stdout open: once the command has exited, the
copy stops after DRAIN_SECONDS.
"""
import os
import signal
import subprocess
import sys
import threading
import time

USAGE = "usage: timestamp_lines.py <out> <timing> -- <command> [args...]"
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
DRAIN_SECONDS = 2


def copy_lines(source, out, timing):
    """Copies source to out line by line, writing each line's index and arrival time (epoch ms) to timing."""
    for index, line in enumerate(iter(source.readline, b"")):
        arrived = int(time.time() * 1000)
        out.write(line)
        out.flush()
        timing.write("%d\t%d\n" % (index, arrived))
        timing.flush()


def signal_group(child, signum):
    """Sends signum to the child's process group (the child itself when the group is gone)."""
    try:
        os.killpg(child.pid, signum)
    except OSError:
        try:
            child.send_signal(signum)
        except OSError:
            pass


def main(argv):
    if len(argv) < 4 or argv[2] != "--":
        print(USAGE, file=sys.stderr)
        return 2
    out_path, timing_path, command = argv[0], argv[1], argv[3:]
    with open(out_path, "wb") as out, open(timing_path, "w", encoding="ascii") as timing:
        try:
            child = subprocess.Popen(command, stdout=subprocess.PIPE, start_new_session=True)
        except OSError as error:
            print("timestamp_lines: cannot run %s: %s" % (command[0], error), file=sys.stderr)
            return 127
        stopping = []

        def forward(signum, _frame):
            stopping.append(signum)
            signal_group(child, signum)

        for signum in FORWARDED_SIGNALS:
            signal.signal(signum, forward)
        copier = threading.Thread(target=copy_lines, args=(child.stdout, out, timing), daemon=True)
        copier.start()
        code = child.wait()
        if stopping:
            signal_group(child, signal.SIGKILL)
        code = 128 - code if code < 0 else code
        copier.join(DRAIN_SECONDS)
        if copier.is_alive():
            # Every line copied so far is flushed; leave without closing the files under the copier.
            os._exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
