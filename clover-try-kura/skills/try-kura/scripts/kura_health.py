#!/usr/bin/env python3
"""Preflight before a Kura run: does the Clover backend answer Kura right now?

    kura_health.py <kura plugin data dir>...

Kura fails open: when Clover does not answer, every hook lets the run go on
unreviewed, and the run looks like one where Kura found nothing. So the Kura
run starts only once the plugin itself reaches Clover.

The check is the plugin's own install check (`clover-hook codex-doctor`): it
signs in with the plugin's credentials and writes one install-check prompt to
the endpoint log-prompt uses, under a session id of its own. It runs the way
the plugin's launcher does (CLAUDE_PLUGIN_DATA, the data dir's env.sh), so this
script never reads a credential, and it prints only a classified cause, never
the binary's message.

The first data dir holding a binary is checked. A failure is retried after
each wait (TRY_KURA_PREFLIGHT_WAITS, seconds; the default outlasts the
plugin's one-minute skip of a backend that did not answer). Exit 0: Clover
answered, or there is nothing to check (no binary yet, one without the
check, or saved credentials that do not sign in: the session refreshes them
from the plugin's options or reads them from settings, which this check cannot
see). Exit 5: Clover still did not answer.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

EXIT_NOT_ANSWERING = 5
DEFAULT_WAITS = (20, 45)
# Credentials the token service rejected, or none saved (auth.go): stale or missing, not an outage. Any other
# sign-in failure (a 5xx, a failed request, a bad answer) is the token service not answering, and is retried.
CREDENTIALS_REJECTED = re.compile(r"missing client_id|auth returned (?:400|401|403)\b")
ATTEMPT_TIMEOUT = 45  # the binary cuts each request at 10s and the token fetch at its own


def _attempt(data_dir):
    """The binary's verdict: {"ok", "stage", "message"}, or None when it gave none."""
    # An empty CODEX_HOME: with no Claude credentials, codex-doctor would load Codex's workspace credentials
    # from there and post the check to that tenant instead.
    try:
        with tempfile.TemporaryDirectory(prefix="try-kura-codex-home-") as codex_home:
            result = subprocess.run(
                ["bash", "-c", '. "$1/env.sh" 2>/dev/null; exec "$1/bin/clover-hook" codex-doctor', "_", data_dir],
                input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=ATTEMPT_TIMEOUT,
                env=dict(os.environ, CLAUDE_PLUGIN_DATA=data_dir, CODEX_HOME=codex_home))
    except subprocess.TimeoutExpired:
        return {"ok": False, "stage": "timeout", "message": "did not answer"}
    except OSError:
        return None
    for line in reversed(result.stdout.decode("utf-8", "replace").splitlines()):
        try:
            verdict = json.loads(line)
        except ValueError:
            continue
        if isinstance(verdict, dict) and "ok" in verdict:
            return verdict
    return None


def _cause(verdict):
    return "the Clover backend did not answer"


def check(data_dirs, waits=DEFAULT_WAITS, sleep=time.sleep):
    data_dir = next((d for d in data_dirs if os.access(os.path.join(d, "bin", "clover-hook"), os.X_OK)), None)
    if data_dir is None:
        print("kura preflight: skipped (Kura's binary is not deployed yet)")
        return 0
    waits = list(waits)
    while True:
        verdict = _attempt(data_dir)
        if verdict is None:
            print("kura preflight: skipped (this Kura version has no health check)")
            return 0
        if verdict.get("ok") is True:
            print("kura preflight: ok")
            return 0
        if verdict.get("stage") == "authentication" and CREDENTIALS_REJECTED.search(str(verdict.get("message", ""))):
            # The saved env.sh is refreshed only when a session starts, and credentials in the settings' env
            # never reach this check: a failed sign-in here says nothing about the session's own.
            print("kura preflight: skipped (Kura could not sign in with its saved credentials; the session "
                  "uses its own, so the run starts)")
            return 0
        if not waits:
            print("kura preflight: failed: %s" % _cause(verdict))
            return EXIT_NOT_ANSWERING
        wait = waits.pop(0)
        print("try-kura: %s; retrying in %ss" % (_cause(verdict), wait), file=sys.stderr)
        sleep(wait)


def _waits_from_env():
    raw = os.environ.get("TRY_KURA_PREFLIGHT_WAITS")
    if raw is None:
        return DEFAULT_WAITS
    try:
        return tuple(max(0, int(part)) for part in raw.split())
    except ValueError:
        return DEFAULT_WAITS


def main(argv):
    if not argv:
        print("usage: kura_health.py <kura plugin data dir>...", file=sys.stderr)
        return 2
    return check(argv, waits=_waits_from_env())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
