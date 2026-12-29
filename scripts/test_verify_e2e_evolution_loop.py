"""Unit tests for the evolution-loop integrity verifier."""
import contextlib, importlib.util, io, json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
_HERE=os.path.dirname(__file__)
_spec=importlib.util.spec_from_file_location("verify_e2e_evolution_loop",
    os.path.join(_HERE,"verify_e2e_evolution_loop.py"))
mod=importlib.util.module_from_spec(_spec); _spec.loader.exec_module(mod)

class TestMalformed(unittest.TestCase):
    def test_untitled_no_runtime_is_malformed(self):
        bad,_=mod._is_malformed_open_incident({"status":"open","id":"i1","title":"Untitled Incident"})
        self.assertTrue(bad)
    def test_well_formed_open_ok(self):
        bad,_=mod._is_malformed_open_incident({"status":"open","id":"i2","runtime_id":"rt-1","title":"Drawdown breach"})
        self.assertFalse(bad)
    def test_closed_incident_ignored(self):
        bad,_=mod._is_malformed_open_incident({"status":"closed","id":"i3","title":"Untitled Incident"})
        self.assertFalse(bad)
    def test_missing_runtime_flagged(self):
        bad,d=mod._is_malformed_open_incident({"status":"open","id":"i4","title":"Real title"})
        self.assertTrue(bad); self.assertIn("no runtime_id",d)


TOKEN = "pm-reader-token"
TENANT = "tenant-a"
BINDING = {
    "binding_id": "bind-1", "status": "active", "artifact_id": "art-v1", "artifact_version": "1.0.0",
    "persona_id": "persona-1", "runtime_id": "rt-1", "capital_pool_id": "pool-1",
    "persona_capital_binding_id": "pcb-1", "metadata": {},
}
SERVICES = ("TELEMETRY", "INCIDENTS", "POSTMORTEMS", "EVOLUTION", "DEPLOYMENT", "REGISTRY", "CAPITAL",
            "GOVERNANCE", "RUNTIME_MANAGER")
AUTH_ENV = ("POSTMORTEMS_AUTH_TOKEN", "POSTMORTEMS_AUTH_TOKEN_FILE", "POSTMORTEMS_DEFAULT_TENANT_ID")


class _Loopback:
    """Loopback HTTP server that records every request and answers with ``respond(method, path, headers)``."""

    def __init__(self, respond):
        self.requests = requests = []

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                requests.append((self.command, self.path, dict(self.headers)))
                status, body, *extra = respond(self.command, self.path, self.headers)
                self.send_response(status)
                for name, value in (extra[0] if extra else {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_GET = do_POST = _serve

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def _other_services(method, path, headers):
    """BFF, telemetry, incidents, evolution, capital and registry up to step 4."""
    if path.startswith("/bff/runtimes"):
        return 200, {"items": [BINDING]}
    if path.endswith("/consume-threshold"):
        return 201, {"status": "open"}
    if "/strategy-artifacts/" in path or path.endswith("/ingest") or path.endswith("/status"):
        return 200, {}
    return 200, []


class TestPostmortemsReadAuth(unittest.TestCase):
    """Steps 1-5 against loopback services. The publish POST answers 500, which ends the run after step 4."""

    def _run(self, read, env=None):
        """Return (error message, stdout, postmortems requests, other requests)."""
        def postmortems(method, path, headers):
            return (500, "stop here") if method == "POST" else read(headers)

        pm, other = _Loopback(postmortems), _Loopback(_other_services)
        self.addCleanup(pm.close)
        self.addCleanup(other.close)
        clean = {k: v for k, v in os.environ.items() if k not in AUTH_ENV}
        clean.update({f"{name}_API_URL": other.url for name in SERVICES})
        clean.update({"POSTMORTEMS_API_URL": pm.url, "BFF_TOKEN": "bff-token",
                      "EVOLUTION_AUTH_TOKEN": "evolution-token", **(env or {})})
        out = io.StringIO()
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(mod.time, "sleep"), \
                contextlib.redirect_stdout(out), self.assertRaises(RuntimeError) as caught:
            mod.run_full_cycle_verification(other.url, "bff-token", None)
        return str(caught.exception), out.getvalue(), pm.requests, other.requests

    @staticmethod
    def _owner(headers):
        """Postmortems as PR #9144 guards it: 401 anonymous or wrong bearer, 403 wrong tenant."""
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 401, {"detail": f"Unauthorized: {headers.get('Authorization')}"}
        if headers.get("X-Tenant-Id") != TENANT:
            return 403, {"detail": "tenant"}
        return 200, [{"status": "draft"}]

    def test_credential_and_tenant_reach_only_postmortems(self):
        error, _, pm, other = self._run(
            self._owner, {"POSTMORTEMS_AUTH_TOKEN": TOKEN, "POSTMORTEMS_DEFAULT_TENANT_ID": TENANT})
        self.assertIn("Postmortem publication failed", error)
        (_, _, read), (method, path, publish) = pm
        self.assertEqual((read["Authorization"], read["X-Tenant-Id"]), (f"Bearer {TOKEN}", TENANT))
        self.assertEqual((method, path.rsplit("/", 1)[1]), ("POST", "status"))
        self.assertEqual((publish["Authorization"], publish["X-Tenant-Id"]), (f"Bearer {TOKEN}", TENANT))
        for headers in [h for _, _, h in other]:
            self.assertNotIn("X-Tenant-Id", headers)
            self.assertNotIn(TOKEN, str(headers))

    def test_publication_walks_review_and_approval_in_order(self):
        sent = []

        def walk(method, path, headers):
            if method != "POST":
                return 200, [{"status": "draft"}]
            sent.append(headers.get("Authorization"))
            return (200, {}) if len(sent) < 3 else (403, {"detail": headers.get("Authorization")})

        pm, other = _Loopback(walk), _Loopback(_other_services)
        self.addCleanup(pm.close)
        self.addCleanup(other.close)
        clean = {k: v for k, v in os.environ.items() if k not in AUTH_ENV}
        clean.update({f"{name}_API_URL": other.url for name in SERVICES})
        clean.update({"POSTMORTEMS_API_URL": pm.url, "POSTMORTEMS_AUTH_TOKEN": TOKEN,
                      "EVOLUTION_AUTH_TOKEN": "evolution-token"})
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(mod.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError) as caught:
            mod.run_full_cycle_verification(other.url, "bff-token", None)
        self.assertEqual(sent, [f"Bearer {TOKEN}"] * 3)
        self.assertEqual(str(caught.exception), "Postmortem publication failed at published. Status: 403")

    def test_credential_without_tenant_sends_only_the_bearer(self):
        _, _, pm, _ = self._run(lambda h: (200, [{"status": "draft"}]), {"POSTMORTEMS_AUTH_TOKEN": TOKEN})
        self.assertEqual(pm[0][2]["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("X-Tenant-Id", pm[0][2])

    def test_credential_file_is_used(self):
        with tempfile.NamedTemporaryFile("w") as handle:  # created 0600
            handle.write(TOKEN + "\n")
            handle.flush()
            _, _, pm, _ = self._run(lambda h: (200, [{"status": "draft"}]),
                                    {"POSTMORTEMS_AUTH_TOKEN_FILE": handle.name})
        self.assertEqual(pm[0][2]["Authorization"], f"Bearer {TOKEN}")

    def test_no_credential_reads_anonymously_and_borrows_nothing(self):
        error, _, pm, _ = self._run(lambda h: (200, [{"status": "draft"}]),
                                    {"POSTMORTEMS_DEFAULT_TENANT_ID": TENANT})
        self.assertIn("Postmortem publication failed", error)
        self.assertNotIn("Authorization", pm[0][2])
        self.assertNotIn("X-Tenant-Id", pm[0][2])

    def test_denied_read_fails_on_the_first_answer(self):
        for name, status, env in (
            ("anonymous", 401, {}),
            ("wrong credential", 401, {"POSTMORTEMS_AUTH_TOKEN": "wrong-credential"}),
            ("wrong tenant", 403, {"POSTMORTEMS_AUTH_TOKEN": TOKEN, "POSTMORTEMS_DEFAULT_TENANT_ID": "tenant-b"}),
        ):
            with self.subTest(name):
                error, out, pm, _ = self._run(self._owner, env)
                self.assertIn(f"Postmortems read authorization denied (HTTP {status})", error)
                self.assertNotIn("was not created", error)
                self.assertEqual(len(pm), 1)
                self.assertNotIn(env.get("POSTMORTEMS_AUTH_TOKEN", "Bearer"), error + out)

    def test_transient_errors_and_empty_lists_keep_polling(self):
        answers = iter([(503, {}), (200, []), (500, {}), (200, [{"status": "draft"}])])
        error, _, pm, _ = self._run(lambda h: next(answers))
        self.assertIn("Postmortem publication failed", error)
        self.assertEqual([m for m, _, _ in pm], ["GET"] * 4 + ["POST"])

    def test_draft_that_never_appears_is_still_reported_as_not_created(self):
        error, _, pm, _ = self._run(lambda h: (200, []))
        self.assertIn("Postmortem draft was not created", error)
        self.assertEqual(len(pm), 15)

    def test_redirect_does_not_carry_the_credential_away(self):
        target = _Loopback(lambda *a: (200, [{"status": "draft"}]))
        self.addCleanup(target.close)
        self._run(lambda h: (302, {}, {"Location": target.url + "/elsewhere"}),
                  {"POSTMORTEMS_AUTH_TOKEN": TOKEN, "POSTMORTEMS_DEFAULT_TENANT_ID": TENANT})
        self.assertEqual(len(target.requests), 1)
        self.assertNotIn("Authorization", target.requests[0][2])
        self.assertNotIn("X-Tenant-Id", target.requests[0][2])

    def test_malformed_credential_is_rejected_before_any_request(self):
        for token in ("sec ret-value", "sec\nret-value", "sec\u00e9ret-value"):
            with self.subTest(repr(token)):
                error, out, pm, other = self._run(self._owner, {"POSTMORTEMS_AUTH_TOKEN": token})
                self.assertEqual(error, "POSTMORTEMS_AUTH_TOKEN is malformed")
                self.assertEqual((pm, other), ([], []))
                self.assertNotIn("ret-value", out)

    def test_direct_execution_imports_and_hides_a_malformed_credential(self):
        bff = _Loopback(_other_services)
        self.addCleanup(bff.close)
        env = {k: v for k, v in os.environ.items() if k not in AUTH_ENV + ("PYTHONPATH",)}
        # Every service URL, so a regression can never inject into a stack on the default local ports.
        env.update({f"{name}_API_URL": bff.url for name in SERVICES})
        env.update({"BFF_BASE": bff.url, "POSTMORTEMS_AUTH_TOKEN": "sec ret-value"})
        done = subprocess.run([sys.executable, os.path.abspath(mod.__file__)], cwd=tempfile.gettempdir(),
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("POSTMORTEMS_AUTH_TOKEN is malformed", done.stderr)
        self.assertNotIn("ret-value", done.stdout + done.stderr)
        self.assertEqual({(m, p) for m, p, _ in bff.requests},
                         {("GET", "/bff/incidents"), ("GET", "/bff/evolution-programs")})


if __name__=="__main__": unittest.main()
