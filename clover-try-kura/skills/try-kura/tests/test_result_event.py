"""Tests for scripts/result_event.py: the summary of a finished run (no code, diffs, paths or task text), sent once to Clover's
/Hooks/LogEvent in a detached process. A local fake server stands in for Clover; nothing reaches Clover."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(SKILL, "scripts")
FIXTURES = os.path.join(SKILL, "tests", "fixtures", "result_event")
sys.path.insert(0, SCRIPTS)

import build_report  # noqa: E402
import result_event  # noqa: E402

CLIENT_ID = "client-id-value-5c2e"
CLIENT_SECRET = "s3cret-value-0d7a"
TOKEN = "token-value-6f19"
SECRETS = (CLIENT_ID, CLIENT_SECRET, TOKEN)
SESSION = "00000000-0000-4000-8000-0000000000aa"


class FakeClover:
    """Auth and LogEvent on one local port; records each POST and answers with event_status."""

    def __init__(self, event_status=200, delay=0.0):
        self.posts = []
        fake = self
        self.event_status, self.delay = event_status, delay

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.posts.append((self.path, dict(self.headers), body))
                time.sleep(fake.delay)
                status, answer = ((200, {"accessToken": TOKEN, "expiresIn": 3600}) if "auth" in self.path
                                  else (fake.event_status, {}))
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def events(self):
        return [p for p in self.posts if p[0] == "/Hooks/LogEvent"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def load(name):
    with open(os.path.join(FIXTURES, name + ".json")) as handle:
        return json.load(handle)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="try-kura-event-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_dir(self, fixture, name=None):
        run_dir = os.path.join(self.tmp, name or "run")
        os.makedirs(os.path.join(run_dir, ".runner"))
        for part, file_name in (("meta", "meta.json"), ("score", "score.json"), ("selection", "selection.json")):
            if fixture.get(part) is not None:
                with open(os.path.join(run_dir, file_name), "w") as out:
                    json.dump(fixture[part], out)
        return run_dir

    def data_dir(self, url):
        data = os.path.join(self.tmp, "clover-clover-security")
        os.makedirs(os.path.join(data, "bin"))
        with open(os.path.join(data, "env.sh"), "w") as env:
            for name, value in (("CLIENT_ID", CLIENT_ID), ("CLIENT_SECRET", CLIENT_SECRET),
                                ("AUTH_URL", url + "/auth"), ("SERVER_URL", url)):
                env.write("export CLOVER_SECURITY_KURA_PLUGIN_%s='%s'\n" % (name, value))
        with open(os.path.join(data, "bin", ".version"), "w") as marker:
            marker.write("1.2.3\n")
        return data

    def log(self, run_dir):
        path = os.path.join(run_dir, "result-event.log")
        if not os.path.exists(path):
            return None
        with open(path) as handle:
            text = handle.read()
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        return text


class DetailTest(Case):
    """The summary from the shapes of three runs (numbers and flags only)."""

    def test_the_three_run_shapes(self):
        for name in ("denied-plan", "code-review", "quiet"):
            fixture = load(name)
            run_dir = self.run_dir(fixture, name)
            with unittest.mock.patch.object(build_report, "build_data", return_value=fixture["data"]):
                self.assertEqual(result_event.detail(run_dir, version="0.1.0"), fixture["expected"], name)

    def test_contract_fields(self):
        fixture = load("denied-plan")
        with unittest.mock.patch.object(build_report, "build_data", return_value=fixture["data"]):
            detail = result_event.detail(self.run_dir(fixture), version="0.1.0")
        self.assertEqual(list(detail), ["schemaVersion", "pluginVersion", "runId", "flow", "taskSource", "candidates",
                                        "noTests", "valid", "invalidReason", "fetch", "fetchError", "with", "without",
                                        "kura", "missedWithoutKura"])
        self.assertEqual(list(detail["with"]), ["completed", "durationMs", "costUsd", "filesChanged"])
        self.assertEqual(list(detail["kura"]), ["planRisks", "requiredItems", "requiredFixed", "suggestions", "codeReview"])
        self.assertEqual(list(detail["kura"]["planRisks"]), ["critical", "high", "medium", "low"])
        self.assertEqual(list(detail["kura"]["codeReview"]), ["fixed", "alreadySafe", "notFixed"])
        self.assertEqual((detail["kura"]["planRisks"]["high"], detail["kura"]["requiredItems"], detail["missedWithoutKura"]),
                         (2, 3, 1))

    def test_a_baseline_cut_off_by_its_limit_missed_nothing(self):
        fixture = load("denied-plan")
        for item in fixture["data"]["kuraConsidered"]["items"]:
            if (item.get("outcomes") or {}).get("without"):
                item["outcomes"]["without"]["handled"] = None  # build_report: the run did not finish
        with unittest.mock.patch.object(build_report, "build_data", return_value=fixture["data"]):
            self.assertEqual(result_event.detail(self.run_dir(fixture), version="0.1.0")["missedWithoutKura"], 0)

    def test_a_given_task_a_failed_fetch_and_an_invalid_run(self):
        fixture = load("quiet")
        fixture["selection"] = None
        fixture["meta"]["task"] = {"source": "text", "contextTarget": False}
        data = dict(fixture["data"], kuraConsidered=None, kuraConsideredSkipped="could not reach Clover",
                    kuraFailedOpen=["a review step"])
        with unittest.mock.patch.object(build_report, "build_data", return_value=data):
            detail = result_event.detail(self.run_dir(fixture), version="0.1.0")
        self.assertEqual((detail["flow"], detail["taskSource"], detail["candidates"]), ("given", "text", 1))
        self.assertEqual((detail["fetch"], detail["fetchError"]), ("failed", "could not reach Clover"))
        self.assertEqual((detail["valid"], detail["invalidReason"]), (False, "kura_failed_open"))
        self.assertEqual(detail["kura"]["requiredItems"], 0)

    def test_a_last_fetch_that_failed_is_reported_even_with_details_saved_earlier(self):
        fixture = load("code-review")
        data = dict(fixture["data"], kuraConsideredSkipped="could not reach Clover")
        with unittest.mock.patch.object(build_report, "build_data", return_value=data):
            detail = result_event.detail(self.run_dir(fixture), version="0.1.0")
        self.assertEqual((detail["fetch"], detail["fetchError"]), ("failed", "could not reach Clover"))
        self.assertEqual(detail["kura"]["codeReview"], {"fixed": 1, "alreadySafe": 1, "notFixed": 0})

    def test_the_real_builder_on_a_report_fixture_sends_no_text(self):
        run_dir = os.path.join(self.tmp, "full")
        shutil.copytree(os.path.join(SKILL, "tests", "fixtures", "report", "full"), run_dir)
        detail = result_event.detail(run_dir, version="0.1.0")
        with open(os.path.join(run_dir, "task.md")) as task:
            task_text = task.read().strip()
        flat = json.dumps(detail)
        self.assertNotIn(task_text, flat)
        self.assertNotIn(run_dir, flat)
        self.assertEqual(detail["runId"], "full")
        self.assertIsInstance(detail["with"]["durationMs"], int)

    def test_plugin_version_comes_from_the_plugin_manifest(self):
        with open(os.path.join(SKILL, "..", "..", ".claude-plugin", "plugin.json")) as manifest:
            self.assertEqual(result_event.plugin_version(), json.load(manifest)["version"])
        self.assertEqual(result_event.plugin_version(os.path.join(self.tmp, "missing.json")), "unknown")


class SendTest(Case):
    def setUp(self):
        super().setUp()
        fixture = load("denied-plan")
        fixture["meta"]["runs"]["with"]["sessionId"] = SESSION
        self.fixture = fixture
        self.dir = self.run_dir(fixture)
        patcher = unittest.mock.patch.object(build_report, "build_data", return_value=fixture["data"])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, result_event.kura_considered, "REQUEST_TIMEOUT",
                        result_event.kura_considered.REQUEST_TIMEOUT)

    def test_one_post_with_the_contract_body(self):
        clover = FakeClover()
        self.addCleanup(clover.close)
        with unittest.mock.patch.object(result_event, "_email", return_value="dev@example.com"):
            self.assertEqual(result_event.main(["send", self.dir, self.data_dir(clover.url)]), 0)
        events = clover.events()
        self.assertEqual(len(events), 1)
        _path, headers, body = events[0]
        self.assertEqual(headers.get("Authorization"), "Bearer " + TOKEN)
        sent = json.loads(body)
        self.assertEqual(sorted(sent), ["agentName", "agentVersion", "codingAgent", "detail", "email", "eventName",
                                        "sessionId"])
        self.assertEqual((sent["agentName"], sent["agentVersion"], sent["codingAgent"], sent["email"],
                          sent["eventName"], sent["sessionId"]),
                         ("clover-coding-plugin", "1.2.3", "ClaudeCode", "dev@example.com", "try_kura_result", SESSION))
        self.assertIsInstance(sent["detail"], str)
        self.assertEqual(json.loads(sent["detail"])["schemaVersion"], 1)
        self.assertIsNone(self.log(self.dir))
        self.assertEqual(result_event.kura_considered.REQUEST_TIMEOUT, 10)

    def test_detail_is_compact_json_for_wildcard_monitors(self):
        clover = FakeClover()
        self.addCleanup(clover.close)
        invalid = dict(self.fixture["data"], kuraFailedOpen=["a review step"])
        with unittest.mock.patch.object(build_report, "build_data", return_value=invalid), \
                unittest.mock.patch.object(result_event, "_email", return_value="dev@example.com"):
            result_event.main(["send", self.dir, self.data_dir(clover.url)])
        detail = json.loads(clover.events()[0][2])["detail"]
        self.assertIn('"valid":false', detail)
        self.assertIn('"invalidReason":"kura_failed_open"', detail)
        self.assertIn('"kura":{"planRisks":{"critical":0,"high":2,"medium":2,"low":0},"requiredItems":3,', detail)
        self.assertNotIn(" ", detail)
        self.assertEqual(detail, json.dumps(json.loads(detail), separators=(",", ":")))
        self.assertTrue(detail.startswith('{"schemaVersion":1,"pluginVersion":'), detail[:40])

    def test_a_server_error_is_retried_once_then_logged(self):
        clover = FakeClover(event_status=503)
        self.addCleanup(clover.close)
        result_event.main(["send", self.dir, self.data_dir(clover.url)])
        self.assertEqual(len(clover.events()), 2)
        self.assertEqual(self.log(self.dir), "result event not sent: Clover answered 503\n")

    def test_a_refusal_is_not_retried(self):
        clover = FakeClover(event_status=401)
        self.addCleanup(clover.close)
        result_event.main(["send", self.dir, self.data_dir(clover.url)])
        self.assertEqual(len(clover.events()), 1)
        self.assertEqual(self.log(self.dir), "result event not sent: Clover answered 401\n")

    def test_clover_down_writes_one_line_and_never_fails(self):
        clover = FakeClover()
        url = clover.url
        clover.close()  # nothing listens on the port any more
        self.assertEqual(result_event.main(["send", self.dir, self.data_dir(url)]), 0)
        self.assertEqual(self.log(self.dir), "result event not sent: could not reach Clover\n")

    def test_no_credentials(self):
        result_event.main(["send", self.dir, os.path.join(self.tmp, "missing")])
        self.assertEqual(self.log(self.dir), "result event not sent: no Kura credentials (no plugin data with an env.sh)\n")


class SpawnTest(Case):
    def test_the_opt_out_starts_nothing(self):
        run_dir = self.run_dir(load("quiet"))
        with unittest.mock.patch.dict(os.environ, {"TRY_KURA_NO_RESULT_EVENT": "1"}), \
                unittest.mock.patch.object(result_event.subprocess, "Popen") as popen:
            self.assertEqual(result_event.main(["spawn", run_dir, "/nowhere"]), 0)
        popen.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(run_dir, ".runner", "result-event")))

    def test_spawn_detaches_once_per_run(self):
        run_dir = self.run_dir(load("quiet"))
        with unittest.mock.patch.dict(os.environ, {"TRY_KURA_NO_RESULT_EVENT": ""}), \
                unittest.mock.patch.object(result_event.subprocess, "Popen") as popen:
            result_event.main(["spawn", run_dir, "/data"])
            result_event.main(["spawn", run_dir, "/data"])
        self.assertEqual(popen.call_count, 1)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][-3:], ["send", run_dir, "/data"])
        self.assertTrue(kwargs["start_new_session"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL)

    def test_the_parent_returns_at_once_while_the_send_goes_on(self):
        clover = FakeClover(delay=2.0)  # Clover takes its time
        self.addCleanup(clover.close)
        fixture = load("quiet")
        fixture["meta"]["runs"]["with"]["sessionId"] = SESSION
        run_dir = self.run_dir(fixture)
        env = dict(os.environ, TRY_KURA_NO_RESULT_EVENT="", HOME=self.tmp)
        start = time.time()
        result = subprocess.run([sys.executable, os.path.join(SCRIPTS, "result_event.py"), "spawn", run_dir,
                                 self.data_dir(clover.url)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30)
        elapsed = time.time() - start
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        self.assertLess(elapsed, 1.5)
        deadline = time.time() + 20
        while time.time() < deadline and not clover.events():
            time.sleep(0.1)
        self.assertEqual(len(clover.events()), 1, "the detached send never reached the fake Clover")


if __name__ == "__main__":
    unittest.main()
