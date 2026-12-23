"""Tests for scripts/kura_considered.py: after both runs, fetch what Clover's reviews raised in each run's
session (GET /Hooks/GetSessionConsideredRequirements) with the Kura plugin's own credentials, and save it
for the report. A local fake server stands in for Clover's auth host and API; nothing reaches Clover."""
import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import kura_considered  # noqa: E402

CLIENT_ID = "client-id-value-7f3a"
CLIENT_SECRET = "s3cret-value-9b1c"
CACHED_TOKEN = "cached-token-value-44d0"
FRESH_TOKEN = "fresh-token-value-81e2"
SECRETS = (CLIENT_ID, CLIENT_SECRET, CACHED_TOKEN, FRESH_TOKEN)
WITHOUT_SESSION = "204bb187-6a12-4bf2-82bc-9549bc4bab62"
WITH_SESSION = "aa2e61ea-024a-4649-b1d0-e735f4e4edfd"

PLAN_REQUIREMENT = {
    "Classification": "Must", "Status": "Pending", "Name": "Restrict guest pass area assignment to host permissions",
    "Requirement": "Refuse areas the host cannot enter.", "Priority": "High",
    "PriorityReasoning": "Takes the severity of the threat it closes.",
    "Explanation": "A host cannot give a guest pass an area that the host cannot enter.",
    "PlanQuote": None, "SkipReason": None, "CoverageSource": "ReviewContext",
    "SourceThreats": [{"Title": "Area access elevation via arbitrary area assignment", "ThreatLevel": "High",
                       "Category": "Elevation of Privilege"}]}
IMPLEMENTATION_THREAT = {
    "Title": "Guest pass opens areas the host lacks", "Severity": 4, "Category": "Elevation of Privilege",
    "Description": "The create endpoint passes areas through unchecked.", "Outcome": "Mitigated",
    "Requirements": [{"TailoredRequirement": "Check every requested area against the host's permissions.",
                      "Status": "Resolved",
                      "Evidence": [{"FilePath": "src/passes/guestPassService.js", "LineNumber": 48,
                                    "Snippet": "const hostAreas = host.areas();"}]}]}


def session(mode, plan_requirements=(), implementation=()):
    return {"Status": "Found", "Message": None,
            "PlanReview": [{"InterventionMode": mode, "PlanStatus": "Approved", "RequirementsGenerated": True,
                            "Title": "Plan: Guest pass download endpoint", "CreatedAt": "2026-12-09T12:38:51Z",
                            "Requirements": list(plan_requirements)}],
            "ImplementationReview": list(implementation)}


class FakeClover:
    """Clover's auth host and API on one local port. Records every request; answers as configured.

    With a certificate (a PEM holding its key too), it speaks HTTPS."""

    def __init__(self, certificate=None):
        self.requests = []
        self.auth_status = 200
        self.auth_body = {"accessToken": FRESH_TOKEN, "expiresIn": 3600}
        self.api = {}  # session id -> (status, body)
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append(("POST", self.path, dict(self.headers), body))
                self.answer(fake.auth_status, fake.auth_body)

            def do_GET(self):
                fake.requests.append(("GET", self.path, dict(self.headers), b""))
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                status, body = fake.api.get((query.get("agentSessionId") or [""])[0],
                                            (200, {"Status": "SessionNotFound", "Message": "no such session"}))
                self.answer(status, body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if certificate:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate)
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
            self.server.handle_error = lambda *args: None  # a refused handshake is expected, not noise
        self.url = "%s://127.0.0.1:%d" % ("https" if certificate else "http", self.server.server_address[1])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def gets(self):
        return [r for r in self.requests if r[0] == "GET"]

    def posts(self):
        return [r for r in self.requests if r[0] == "POST"]


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clover = FakeClover()
        self.addCleanup(self.clover.close)
        self.data = os.path.join(self.tmp, "clover-clover-security")
        os.makedirs(self.data)
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.run_dir)
        with open(os.path.join(self.run_dir, "meta.json"), "w") as meta:
            json.dump({"runs": {"without": {"sessionId": WITHOUT_SESSION}, "with": {"sessionId": WITH_SESSION}}}, meta)
        self.env(CLIENT_ID=CLIENT_ID, CLIENT_SECRET=CLIENT_SECRET, AUTH_URL=self.clover.url,
                 SERVER_URL=self.clover.url + "/")
        self.clover.api[WITHOUT_SESSION] = (200, session("Disabled", [PLAN_REQUIREMENT]))
        self.clover.api[WITH_SESSION] = (200, session("AnyTask", [dict(PLAN_REQUIREMENT, Classification="Optional")],
                                                      [IMPLEMENTATION_THREAT]))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def env(self, **settings):
        with open(os.path.join(self.data, "env.sh"), "w") as env:
            for name, value in settings.items():
                env.write("export CLOVER_SECURITY_KURA_PLUGIN_%s='%s'\n" % (name, value))
        os.chmod(os.path.join(self.data, "env.sh"), 0o600)

    def token_file(self, token=CACHED_TOKEN, expires_in=3600, issued_for=None):
        if issued_for is None:
            issued_for = hashlib.sha256("\x00".join(
                [CLIENT_ID, CLIENT_SECRET, self.clover.url, self.clover.url]).encode()).hexdigest()
        path = os.path.join(self.data, "token.json")
        with open(path, "w") as cache:
            json.dump({"token": token, "expires_at": int(time.time()) + expires_in, "issued_for": issued_for}, cache)
        return path

    def fetch(self, data_dirs=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = kura_considered.main(["fetch", self.run_dir] + (data_dirs if data_dirs is not None else [self.data]))
        output = out.getvalue()
        for secret in SECRETS:
            self.assertNotIn(secret, output)
        for name in os.listdir(self.run_dir):
            with open(os.path.join(self.run_dir, name), encoding="utf-8") as saved:
                content = saved.read()
            for secret in SECRETS:
                self.assertNotIn(secret, content, name)
        self.assertEqual(code, 0)  # never fails the run
        return output

    def saved(self, side):
        path = os.path.join(self.run_dir, "kura-considered.%s.json" % side)
        if not os.path.exists(path):
            return None
        with open(path) as saved:
            return json.load(saved)

    def assert_skipped(self, output, cause):
        self.assertIsNone(self.saved("without"))
        self.assertIsNone(self.saved("with"))
        self.assertEqual(len(output.strip().splitlines()), 1, output)
        self.assertIn("skipped", output)
        self.assertIn(cause, output)

    # --- auth -------------------------------------------------------------------

    def test_a_valid_cached_token_is_used_without_signing_in(self):
        cache = self.token_file()
        with open(cache) as before:
            cached = before.read()

        output = self.fetch()

        self.assertEqual(self.clover.posts(), [])
        self.assertEqual([r[2].get("Authorization") for r in self.clover.gets()], ["Bearer " + CACHED_TOKEN] * 2)
        self.assertEqual(sorted(urllib.parse.urlparse(r[1]).path for r in self.clover.gets()),
                         ["/Hooks/GetSessionConsideredRequirements"] * 2)
        with open(cache) as after:
            self.assertEqual(after.read(), cached)  # never written
        self.assertIn("fetched", output)

    def test_an_expired_token_is_exchanged_for_a_fresh_one(self):
        self.token_file(expires_in=-10)

        self.fetch()

        self.assertEqual(len(self.clover.posts()), 1)
        _, path, _, body = self.clover.posts()[0]
        self.assertEqual(path, "/identity/resources/auth/v1/api-token")
        self.assertEqual(json.loads(body), {"clientId": CLIENT_ID, "secret": CLIENT_SECRET})
        self.assertEqual({r[2].get("Authorization") for r in self.clover.gets()}, {"Bearer " + FRESH_TOKEN})

    def test_a_token_issued_under_other_credentials_is_not_reused(self):
        self.token_file(issued_for="another-install")

        self.fetch()

        self.assertEqual(len(self.clover.posts()), 1)
        self.assertEqual({r[2].get("Authorization") for r in self.clover.gets()}, {"Bearer " + FRESH_TOKEN})

    def test_no_token_file_signs_in(self):
        self.fetch()

        self.assertEqual(len(self.clover.posts()), 1)
        self.assertIsNotNone(self.saved("with"))

    # --- failures skip the section ------------------------------------------------

    def test_no_plugin_data_dir_skips(self):
        self.assert_skipped(self.fetch(data_dirs=[os.path.join(self.tmp, "missing")]), "no Kura credentials")
        self.assertEqual(self.clover.requests, [])

    def test_no_credentials_skip(self):
        self.env(AUTH_URL=self.clover.url, SERVER_URL=self.clover.url)
        self.assert_skipped(self.fetch(), "no Kura credentials")
        self.assertEqual(self.clover.requests, [])

    def test_a_refused_sign_in_skips(self):
        self.clover.auth_status = 401
        self.clover.auth_body = {"error": "bad secret " + CLIENT_SECRET}
        self.assert_skipped(self.fetch(), "could not sign in")
        self.assertEqual(self.clover.gets(), [])

    def test_a_sign_in_without_a_token_skips(self):
        self.clover.auth_body = {"expiresIn": 3600}
        self.assert_skipped(self.fetch(), "could not sign in")

    def test_an_endpoint_not_deployed_skips(self):
        for status in (401, 403, 404, 500):
            with self.subTest(status=status):
                self.clover.api[WITH_SESSION] = (status, {"echo": FRESH_TOKEN})
                self.assert_skipped(self.fetch(), str(status))

    def test_a_redirect_is_not_followed_with_the_token(self):
        self.clover.api[WITH_SESSION] = (302, {})
        self.assert_skipped(self.fetch(), "302")
        self.assertEqual(len([r for r in self.clover.gets() if WITH_SESSION in r[1]]), 1)

    def test_the_kura_session_not_found_skips(self):
        self.clover.api[WITH_SESSION] = (200, {"Status": "SessionNotFound", "Message": "unknown session"})
        self.assert_skipped(self.fetch(), "not found")

    def test_a_response_that_is_not_json_skips(self):
        self.clover.api[WITH_SESSION] = (200, "not an object")
        self.assert_skipped(self.fetch(), "unexpected answer")

    def test_an_unreachable_clover_skips(self):
        self.clover.close()
        self.assert_skipped(self.fetch(), "could not reach Clover")

    # --- certificates -------------------------------------------------------------

    def serve_https(self):
        """Clover over HTTPS, for a python3 that ships no certificates (python.org's on macOS). Returns its PEM."""
        pem = os.path.join(self.tmp, "clover.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", pem + ".key", "-out", pem + ".crt"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(pem, "w") as joined:
            for part in (".key", ".crt"):
                with open(pem + part) as source:
                    joined.write(source.read())
        secure = FakeClover(pem)
        self.addCleanup(secure.close)
        secure.api = self.clover.api
        self.clover = secure
        self.env(CLIENT_ID=CLIENT_ID, CLIENT_SECRET=CLIENT_SECRET, AUTH_URL=secure.url, SERVER_URL=secure.url)
        python = unittest.mock.patch.object(kura_considered.ssl, "create_default_context",
                                            lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        python.start()
        self.addCleanup(python.stop)
        return pem + ".crt"

    def test_a_python_without_certificates_uses_the_systems(self):
        certificate = self.serve_https()
        missing = os.path.join(self.tmp, "another-system.pem")
        with unittest.mock.patch.object(kura_considered, "SYSTEM_CA_FILES", (missing, certificate)):
            output = self.fetch()

        self.assertIn("fetched", output)
        self.assertIsNotNone(self.saved("with"))

    def test_certificates_the_user_named_are_never_replaced(self):
        certificate = self.serve_https()
        self.token_file()
        with unittest.mock.patch.object(kura_considered, "SYSTEM_CA_FILES", (certificate,)), \
                unittest.mock.patch.dict(os.environ, {"SSL_CERT_FILE": os.path.join(self.tmp, "corporate.pem")}):
            output = self.fetch()

        self.assertIn("python3 does not trust Clover's certificate", output)
        self.assertIsNone(self.saved("with"))

    def test_an_untrusted_certificate_skips_and_says_so(self):
        self.serve_https()
        self.token_file()
        with unittest.mock.patch.object(kura_considered, "SYSTEM_CA_FILES", ()):
            self.assert_skipped(self.fetch(), "certificate")

        self.assertEqual(self.clover.requests, [])

    def test_a_run_dir_without_session_ids_skips(self):
        os.remove(os.path.join(self.run_dir, "meta.json"))
        self.assert_skipped(self.fetch(), "no session ids")
        self.assertEqual(self.clover.requests, [])

    def test_a_failure_records_its_reason_for_the_report_and_a_later_success_clears_it(self):
        skipped = os.path.join(self.run_dir, kura_considered.SKIPPED_FILE)
        self.fetch(data_dirs=[os.path.join(self.tmp, "missing")])
        with open(skipped) as handle:
            self.assertEqual(json.load(handle), {"reason": "no Kura credentials (no plugin data with an env.sh)"})

        self.token_file()
        self.fetch()
        self.assertIsNotNone(self.saved("with"))
        self.assertFalse(os.path.exists(skipped))

    def test_a_failure_keeps_files_saved_earlier(self):
        with open(os.path.join(self.run_dir, "kura-considered.with.json"), "w") as earlier:
            json.dump({"status": "Found", "plans": []}, earlier)
        self.clover.api[WITH_SESSION] = (404, {})

        self.fetch()

        self.assertEqual(self.saved("with"), {"status": "Found", "plans": []})

    def test_a_baseline_session_clover_never_saw_keeps_the_kura_side(self):
        # In per-run-settings Kura is not loaded in the baseline, so Clover never saw that session.
        del self.clover.api[WITHOUT_SESSION]

        output = self.fetch()

        self.assertIsNone(self.saved("without"))
        self.assertEqual(self.saved("with")["status"], "Found")
        self.assertIn("baseline", output)

    # --- normalization --------------------------------------------------------------

    def test_both_parts_are_normalized_to_the_report_shape(self):
        self.fetch()
        without, kura = self.saved("without"), self.saved("with")

        self.assertEqual(without["agent_session_id"], WITHOUT_SESSION)
        self.assertEqual(without["plans"][0]["intervention_mode"], "Disabled")
        self.assertEqual(without["plans"][0]["requirements"][0], {"id": None,
            "classification": "Must", "status": "Pending",
            "name": "Restrict guest pass area assignment to host permissions",
            "requirement": "Refuse areas the host cannot enter.", "priority": "High",
            "priority_reasoning": "Takes the severity of the threat it closes.",
            "explanation": "A host cannot give a guest pass an area that the host cannot enter.",
            "plan_quote": None, "skip_reason": None, "coverage_source": "ReviewContext",
            "source_threats": [{"title": "Area access elevation via arbitrary area assignment", "threat_level": "High",
                                "category": "Elevation of Privilege"}]})
        self.assertEqual(without["implementation"], [])
        self.assertEqual(kura["implementation"], [{
            "title": "Guest pass opens areas the host lacks", "severity": 4, "category": "Elevation of Privilege",
            "description": "The create endpoint passes areas through unchecked.", "outcome": "Mitigated",
            "requirements": [{"requirement": "Check every requested area against the host's permissions.",
                              "status": "Resolved",
                              "evidence": [{"file": "src/passes/guestPassService.js", "line": 48,
                                            "snippet": "const hostAreas = host.areas();"}]}],
            "covered_candidates": []}])

    def test_a_camel_case_answer_is_read_like_a_pascal_case_one(self):
        # The deployed endpoint answers in camelCase.
        def camel(value):
            if isinstance(value, dict):
                return {key[0].lower() + key[1:]: camel(item) for key, item in value.items()}
            return [camel(item) for item in value] if isinstance(value, list) else value
        pascal = session("AnyTask", [PLAN_REQUIREMENT], [IMPLEMENTATION_THREAT])
        self.clover.api[WITH_SESSION] = (200, camel(pascal))
        self.clover.api[WITHOUT_SESSION] = (200, camel(session("Disabled", [PLAN_REQUIREMENT])))

        self.fetch()

        self.assertEqual(self.saved("with"), kura_considered.normalize(pascal, WITH_SESSION))
        self.assertEqual(self.saved("with")["implementation"][0]["requirements"][0]["evidence"][0]["line"], 48)
        self.assertEqual(self.saved("without")["plans"][0]["requirements"][0]["name"],
                         "Restrict guest pass area assignment to host permissions")

    def test_plan_threats_covered_candidates_and_bare_threats_are_kept(self):
        # As the deployed endpoint answers: the threats each plan review evaluated, and the code review's covered
        # candidates, on a threat with no requirement of its own.
        raw = {"status": "Found", "planReview": [{"title": "Plan", "requirements": [], "threats": [
            {"title": "Cross-account read", "threatLevel": "High", "severity": 4, "likelihood": 3,
             "category": "Information Disclosure", "requirementIds": ["r1"], "abuseScenario": "long"},
            {"title": None}, "junk"]}],
            "implementationReview": [{"title": "Summaries leak", "severity": 3, "outcome": "Covered", "requirements": [],
                                      "coveredCandidates": [
                                          {"requirement": "Store summaries only when allowed.",
                                           "securityControl": "AccessControl",
                                           "evidence": [{"filePath": "src/summary.js", "snippet": "x"}, "junk"]},
                                          {"requirement": None}]}]}

        normalized = kura_considered.normalize(raw, "id")
        # A requirement keeps its id, so the threats' requirementIds can name it.
        with_ids = kura_considered.normalize({"planReview": [{"requirements": [
            {"id": "r1", "name": "Scope keys"}, {"id": True, "name": "Odd id"}, {"name": "No id"}]}]}, "id")
        self.assertEqual([r["id"] for r in with_ids["plans"][0]["requirements"]], ["r1", None, None])
        numbers = kura_considered.normalize({"planReview": [{"requirements": [{"id": 42, "name": "n"}], "threats": [
            {"title": "t", "requirementIds": [42, " r2 ", True, ""]}]}]}, "id")
        self.assertEqual(numbers["plans"][0]["requirements"][0]["id"], "42")
        self.assertEqual(numbers["plans"][0]["threats"][0]["requirement_ids"], ["42", "r2"])

        self.assertEqual(normalized["plans"][0]["threats"], [
            {"title": "Cross-account read", "threat_level": "High", "severity": 4, "likelihood": 3,
             "category": "Information Disclosure", "requirement_ids": ["r1"]}])
        (threat,) = normalized["implementation"]
        self.assertEqual(threat["requirements"], [])
        self.assertEqual(threat["covered_candidates"], [
            {"requirement": "Store summaries only when allowed.", "security_control": "AccessControl",
             "evidence": [{"file": "src/summary.js", "line": None, "snippet": "x"}]}])

    def test_normalization_drops_what_is_not_the_expected_shape(self):
        raw = {"Status": "Found", "PlanReview": [{"Requirements": [{"Name": None}, "junk", {"Name": "kept"}]}, "junk"],
               "ImplementationReview": [{"Title": "t", "Severity": "high", "Requirements": [
                   {"TailoredRequirement": "r", "Evidence": [{"Path": "a.py", "StartLine": "7"}, "junk"]}]}]}

        normalized = kura_considered.normalize(raw, "id")

        self.assertEqual([r["name"] for r in normalized["plans"][0]["requirements"]], ["kept"])
        self.assertIsNone(normalized["implementation"][0]["severity"])
        self.assertEqual(normalized["implementation"][0]["requirements"][0]["evidence"],
                         [{"file": "a.py", "line": 7, "snippet": None}])


if __name__ == "__main__":
    unittest.main()
