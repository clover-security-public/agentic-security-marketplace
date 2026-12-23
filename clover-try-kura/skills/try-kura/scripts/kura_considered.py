#!/usr/bin/env python3
"""What Clover's reviews raised in each run's session, for the report's "What Kura knew" section.

    kura_considered.py fetch <run-dir> <kura data dir>...

After both runs, asks Clover (GET {SERVER_URL}/Hooks/GetSessionConsideredRequirements?agentSessionId=<id>)
for each run's session, with the Kura plugin's own credentials: the first data dir holding an env.sh
(CLOVER_SECURITY_KURA_PLUGIN_{CLIENT_ID,CLIENT_SECRET,AUTH_URL,SERVER_URL}). Its cached token.json is
used when it is still valid and was issued under the same credentials and hosts (the plugin's
tokenIssuer); otherwise the credentials are exchanged for a token, which is kept in memory only.

Saves <run-dir>/kura-considered.{without,with}.json, normalized to the report's shape. On any failure
it prints one line, leaves files saved earlier as they are, and exits 0: the report leaves the section
out, and the run is never failed. Credentials and tokens are never printed, logged or written.
"""
import hashlib
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = "/Hooks/GetSessionConsideredRequirements"
TOKEN_PATH = "/identity/resources/auth/v1/api-token"
DEFAULT_AUTH_URL = "https://auth.cloversec.io"
DEFAULT_SERVER_URL = "https://api.cloversec.io"
SETTINGS = ("CLIENT_ID", "CLIENT_SECRET", "AUTH_URL", "SERVER_URL")
PREFIXES = ("CLOVER_SECURITY_KURA_PLUGIN_", "CAS_CLOVER_PLUGIN_")  # the plugin's settingEnvKeys
REQUEST_TIMEOUT = 20
# Where macOS, Debian, Fedora and SUSE keep the certificates their own tools trust.
SYSTEM_CA_FILES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                   "/etc/ssl/ca-bundle.pem")
SIDES = ("without", "with")
FILES = {"without": "kura-considered.without.json", "with": "kura-considered.with.json"}
# Why the last fetch failed ({"reason": words}), so the report can say its details could not be loaded.
SKIPPED_FILE = "kura-considered.skipped.json"


class Skip(Exception):
    """Why the section is skipped: words only, never a credential, a token or a response body."""


def _say(message):
    print("what kura knew: %s" % message)


# --- credentials ------------------------------------------------------------------

def load_settings(data_dir):
    """The plugin's settings from <data_dir>/env.sh, read the way its launcher does (sourced by bash).

    Values travel through a pipe into this process only. Returns None when there is no env.sh.
    """
    env_file = os.path.join(data_dir, "env.sh")
    if not os.path.isfile(env_file):
        return None
    names = [prefix + name for name in SETTINGS for prefix in PREFIXES]
    script = '. "$1" >/dev/null 2>&1; shift; for n in "$@"; do printf "%s\\0" "${!n}"; done'
    try:
        result = subprocess.run(["bash", "-c", script, "_", env_file] + names, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    values = result.stdout.decode("utf-8", "replace").split("\0")
    found = dict(zip(names, values))
    settings = {}
    for name in SETTINGS:
        settings[name] = next((found.get(prefix + name, "") for prefix in PREFIXES
                               if found.get(prefix + name, "") and not found[prefix + name].startswith("secret:")), "")
    settings["AUTH_URL"] = (settings["AUTH_URL"] or DEFAULT_AUTH_URL).rstrip("/")
    settings["SERVER_URL"] = (settings["SERVER_URL"] or DEFAULT_SERVER_URL).rstrip("/")
    return settings


def token_issuer(settings):
    """The plugin's tokenIssuer: which credentials and hosts a cached token was issued under."""
    return hashlib.sha256("\x00".join(settings[name] for name in SETTINGS).encode("utf-8")).hexdigest()


def cached_token(data_dir, settings):
    try:
        with open(os.path.join(data_dir, "token.json"), encoding="utf-8") as cache:
            cached = json.load(cache)
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or not isinstance(cached.get("token"), str) or not cached["token"]:
        return None
    expires_at = cached.get("expires_at")
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool) or time.time() >= expires_at:
        return None
    if cached.get("issued_for") != token_issuer(settings):
        return None
    return cached["token"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as its own status: urllib would carry the bearer token to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


def _tls_context():
    """Always verifies. python.org's python3 on macOS ships no certificates until its "Install Certificates.command"
    is run, so it would refuse every host: one with none uses the system's. Certificates the user named
    (SSL_CERT_FILE, SSL_CERT_DIR) are never replaced."""
    context = ssl.create_default_context()
    if not context.cert_store_stats()["x509_ca"] and not (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")):
        for path in SYSTEM_CA_FILES:
            try:
                context.load_verify_locations(cafile=path)
                break
            except (OSError, ssl.SSLError):
                continue
    return context


def _request(url, data=None, headers=None):
    """(status, parsed JSON or None). Raises Skip when Clover cannot be reached."""
    request = urllib.request.Request(url, data=data, headers=dict(headers or {}, Accept="application/json"),
                                     method="POST" if data is not None else "GET")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_tls_context()))
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None
    except (urllib.error.URLError, OSError, ValueError) as error:
        if isinstance(getattr(error, "reason", error), ssl.SSLCertVerificationError):
            raise Skip("python3 does not trust Clover's certificate")
        raise Skip("could not reach Clover")
    try:
        return status, json.loads(body.decode("utf-8"))
    except ValueError:
        return status, None


def access_token(data_dir, settings):
    token = cached_token(data_dir, settings)
    if token:
        return token
    if not settings["CLIENT_ID"] or not settings["CLIENT_SECRET"]:
        raise Skip("no Kura credentials")
    body = json.dumps({"clientId": settings["CLIENT_ID"], "secret": settings["CLIENT_SECRET"]}).encode("utf-8")
    status, answer = _request(settings["AUTH_URL"] + TOKEN_PATH, data=body)
    token = answer.get("accessToken") if isinstance(answer, dict) else None
    if status != 200 or not isinstance(token, str) or not token:
        raise Skip("Kura could not sign in (auth answered %d)" % status)
    return token


# --- normalization -----------------------------------------------------------------

def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _items(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _first(item, *keys):
    return next((item[key] for key in keys if item.get(key) is not None), None)


def _fold(value):
    """Every key in lower case: the endpoint has answered in PascalCase and in camelCase."""
    if isinstance(value, dict):
        return {key.lower() if isinstance(key, str) else key: _fold(item) for key, item in value.items()}
    return [_fold(item) for item in value] if isinstance(value, list) else value


def _evidence(item):
    """An item's code evidence: file, line and snippet per entry with a file."""
    found = []
    for entry in _items(item.get("evidence")):
        path = _text(_first(entry, "filepath", "path", "file"))
        if path:
            found.append({"file": path, "line": _int(_first(entry, "linenumber", "line", "startline")),
                          "snippet": _text(_first(entry, "snippet", "code"))})
    return found


def _id(value):
    """A requirement id as text, from a string or a number; None otherwise (the threats name requirements by it)."""
    return (str(value).strip() or None) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def normalize(raw, session_id):
    """The endpoint's answer, keys in any case, in the shape the report reads (snake case, as the tool gave it)."""
    raw = _fold(raw)
    plans = []
    for plan in _items(raw.get("planreview")):
        requirements = []
        for requirement in _items(plan.get("requirements")):
            if not _text(requirement.get("name")):
                continue
            # Its id: the plan review's threats name their requirements by it (requirement_ids).
            requirements.append({
                "id": _id(requirement.get("id")),
                "classification": _text(requirement.get("classification")), "status": _text(requirement.get("status")),
                "name": requirement["name"].strip(), "requirement": _text(requirement.get("requirement")),
                "priority": _text(requirement.get("priority")) if not isinstance(requirement.get("priority"), int)
                else requirement["priority"],
                "priority_reasoning": _text(requirement.get("priorityreasoning")),
                "explanation": _text(requirement.get("explanation")), "plan_quote": _text(requirement.get("planquote")),
                "skip_reason": _text(requirement.get("skipreason")),
                "coverage_source": _text(requirement.get("coveragesource")),
                "source_threats": [{"title": _text(t.get("title")), "threat_level": _text(t.get("threatlevel")),
                                    "category": _text(t.get("category"))}
                                   for t in _items(requirement.get("sourcethreats")) if _text(t.get("title"))]})
        # The threats the plan review evaluated, with or without a requirement (scoring counts them).
        threats = [{"title": t["title"].strip(), "threat_level": _text(t.get("threatlevel")),
                    "severity": _int(t.get("severity")), "likelihood": _int(t.get("likelihood")),
                    "category": _text(t.get("category")),
                    "requirement_ids": [i for i in map(_id, t.get("requirementids") or []) if i]
                    if isinstance(t.get("requirementids"), list) else []}
                   for t in _items(plan.get("threats")) if _text(t.get("title"))]
        plans.append({"title": _text(plan.get("title")), "created_at": _text(plan.get("createdat")),
                      "intervention_mode": _text(plan.get("interventionmode")),
                      "plan_status": _text(plan.get("planstatus")),
                      "requirements_generated": plan.get("requirementsgenerated") is True,
                      "requirements": requirements, "threats": threats})
    implementation = []
    for threat in _items(raw.get("implementationreview")):
        requirements = []
        for requirement in _items(threat.get("requirements")):
            text = _text(requirement.get("tailoredrequirement"))
            if not text:
                continue
            requirements.append({"requirement": text, "status": _text(requirement.get("status")),
                                 "evidence": _evidence(requirement)})
        # Requirements the code review found the diff already covers (a threat may have only these).
        covered = [{"requirement": c["requirement"].strip(), "security_control": _text(c.get("securitycontrol")),
                    "evidence": _evidence(c)}
                   for c in _items(threat.get("coveredcandidates")) if _text(c.get("requirement"))]
        implementation.append({"title": _text(threat.get("title")), "severity": _int(threat.get("severity")),
                               "category": _text(threat.get("category")),
                               "description": _text(threat.get("description")),
                               "outcome": _text(threat.get("outcome")), "requirements": requirements,
                               "covered_candidates": covered})
    return {"agent_session_id": session_id, "status": "Found", "plans": plans, "implementation": implementation}


# --- fetch -------------------------------------------------------------------------

def session_ids(run_dir):
    try:
        with open(os.path.join(run_dir, "meta.json"), encoding="utf-8") as meta_file:
            runs = json.load(meta_file).get("runs") or {}
    except (OSError, ValueError, AttributeError):
        return None
    ids = {side: _text((runs.get(side) or {}).get("sessionId")) if isinstance(runs.get(side), dict) else None
           for side in SIDES}
    return ids if ids["with"] else None


def fetch_session(settings, token, session_id):
    """The normalized session, or None when Clover never saw it (SessionNotFound)."""
    url = "%s%s?%s" % (settings["SERVER_URL"], ENDPOINT, urllib.parse.urlencode({"agentSessionId": session_id}))
    status, answer = _request(url, headers={"Authorization": "Bearer " + token})
    if status != 200:
        raise Skip("Clover answered %d (the endpoint may not be deployed yet)" % status)
    if not isinstance(answer, dict):
        raise Skip("unexpected answer from Clover")
    answer = _fold(answer)
    if answer.get("status") == "SessionNotFound":
        return None
    if answer.get("status") != "Found":
        raise Skip("unexpected answer from Clover")
    return normalize(answer, session_id)


def _write(path, data):
    handle, temp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".kura-considered-")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump(data, out, indent=2)
    os.replace(temp, path)


def fetch(run_dir, data_dirs):
    ids = session_ids(run_dir)
    if ids is None:
        raise Skip("no session ids in meta.json")
    data_dir, settings = next(((d, s) for d, s in ((d, load_settings(d)) for d in data_dirs) if s is not None),
                              (None, None))
    if settings is None:
        raise Skip("no Kura credentials (no plugin data with an env.sh)")
    token = access_token(data_dir, settings)
    found = {}
    for side in ("with", "without"):
        if ids[side]:
            found[side] = fetch_session(settings, token, ids[side])
    if found.get("with") is None:
        raise Skip("the Kura run's session was not found in Clover")
    for side, session in found.items():
        if session is not None:
            _write(os.path.join(run_dir, FILES[side]), session)
    try:
        os.remove(os.path.join(run_dir, SKIPPED_FILE))
    except OSError:
        pass
    count = lambda s: sum(len(p["requirements"]) for p in s["plans"]) if s else 0  # noqa: E731
    message = "fetched (Kura run: %d plan requirements, %d code review threats" % (
        count(found["with"]), len(found["with"]["implementation"]))
    message += "; baseline: %d plan requirements)" % count(found["without"]) if found.get("without") \
        else "; the baseline's session was not found in Clover, so only the Kura run is shown)"
    return message


def main(argv):
    if len(argv) < 2 or argv[0] != "fetch":
        print("usage: kura_considered.py fetch <run-dir> <kura data dir>...", file=sys.stderr)
        return 2
    run_dir = os.path.abspath(argv[1])
    try:
        _say(fetch(run_dir, argv[2:]))
        return 0
    except Skip as skip:
        reason = str(skip)
    except Exception as error:  # never fail the run, and never echo what an error may carry
        reason = type(error).__name__
    _say("skipped: %s; the report says its details could not be loaded" % reason)
    try:
        _write(os.path.join(run_dir, SKIPPED_FILE), {"reason": reason})
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
