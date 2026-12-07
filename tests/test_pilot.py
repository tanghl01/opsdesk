import json
import os
import ssl
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient

from triage.flow_progress import observe_flow
from triage.memory import IncidentStore
from triage.ops_catalog import PROBES, expression
from triage.oidc import CACHE_SECONDS, REFRESH_BACKOFF_SECONDS
from triage.pilot import Catalog, Identity, check_access_token, oidc_keys
from triage.pilot_replay import run_replay
from triage.pilot_session import PilotRequest, resolve_request
from triage.service import ROOT
from triage.team_desk import QueueProgress, create_team_router
from triage.web import app, monitor_access


def catalog():
    return Catalog.model_validate_json((ROOT / "examples/pilot-services.json").read_text(encoding="utf-8"))


class PilotTests(TestCase):
    def test_team_readiness_distinguishes_idle_busy_stalled_and_failed_dispatch(self):
        health = {"status": "ready", "release": "health-test", "schema": 0, "mode": "team"}
        thread = SimpleNamespace(is_alive=lambda: True)
        with (patch("triage.web.health", return_value=health), patch("triage.team_desk.monotonic", return_value=10) as clock,
              patch.object(app.state, "team_queue", (thread, QueueProgress()), create=True)):
            client = TestClient(app)
            self.addCleanup(client.close)
            self.assertEqual(client.get("/readyz").json()["queue"], "starting")
            _, progress = app.state.team_queue
            for state in ("idle", "dispatching", "busy"):
                progress.record(state)
                ready = client.get("/readyz")
                self.assertEqual((ready.status_code, ready.json()["queue"]), (200, state))
            clock.return_value = 30
            response = client.get("/readyz")
            self.assertEqual((response.status_code, response.json()["queue"]), (503, "stalled"))
            progress.record("claim_failed")
            response = client.get("/readyz")
            self.assertEqual(response.json(), {"status": "not_ready", "check": "worker", "queue": "claim_failed"})
            self.assertEqual(client.get("/healthz").json(), health)

    def test_packaged_health_reports_release_and_fails_when_database_is_unavailable(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            desk = root / "opsdesk-ui" / "dist"
            (desk / "assets").mkdir(parents=True)
            (desk / "index.html").touch()
            (desk / "assets" / "bundle.js").touch()
            (root / "release_manifest.json").write_text('{"version":"health-test"}', encoding="utf-8")
            database = IncidentStore(root / "development.sqlite3")
            with database.write() as connection:
                connection.execute("CREATE TABLE team_event(id TEXT PRIMARY KEY)")
            with (patch("triage.web.DESK", desk), patch("triage.web.store", database),
                  patch("triage.web.load_catalog", return_value=catalog()),
                  patch("triage.web.check_access_token") as token, TestClient(app) as client):
                def authorize(value):
                    if not value:
                        raise PermissionError("需要登录。")
                    return Identity("oncall", frozenset({"commerce-oncall"}), time() + 60)

                token.side_effect = authorize
                expected = {"status": "ready", "release": "health-test", "schema": 0, "mode": "team"}
                self.assertEqual(client.get("/healthz").json(), expected)
                self.assertEqual(client.get("/api/team/health").status_code, 401)
                headers = {"Authorization": "Bearer isolated"}
                authenticated = client.get("/api/team/health", headers=headers)
                self.assertEqual(authenticated.json(), expected)
                self.assertEqual(authenticated.headers["cache-control"], "no-store")
                with database.write() as connection:
                    connection.execute("DROP TABLE team_event")
                for path in ("/healthz", "/api/team/health"):
                    response = client.get(path, headers=headers)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json(), {"status": "not_ready", "check": "database"})

    def test_scope_mapping_uses_all_prometheus_labels_and_denies_source_expansion(self):
        identity = Identity("oncall", frozenset({"commerce-oncall"}), time() + 60)
        config = catalog()
        scope = config.resolve("订单接口", identity)
        configured = expression(PROBES["http_p95"], scope.id, 300, labels=scope.sources["prometheus"].labels)
        self.assertIn('cluster="cluster-a"', configured)
        self.assertIn('namespace="commerce"', configured)
        self.assertIn('job="orders-http"', configured)
        for dep in scope.dependencies:
            with self.assertRaises(PermissionError):
                config.resolve(dep, identity)

    def test_company_token_validates_signature_audience_and_groups(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = "https://identity.example.invalid"
        claims = {"sub": "oncall", "iss": issuer, "aud": "triage-api", "exp": int(time()) + 60,
                  "iat": int(time()), "groups": ["commerce-oncall"]}
        matching_keys = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key()))
        environment = {"TRIAGE_OIDC_ISSUER": issuer, "TRIAGE_OIDC_AUDIENCE": "triage-api", "TRIAGE_OIDC_GROUPS_CLAIM": "groups"}
        with patch.dict(os.environ, environment), patch("triage.pilot.oidc_keys", return_value=matching_keys):
            valid = jwt.encode(claims, key, algorithm="RS256")
            self.assertEqual(check_access_token(valid).subject, "oncall")
            wrong_audience = jwt.encode({**claims, "aud": "another-app"}, key, algorithm="RS256")
            with self.assertRaises(PermissionError):
                check_access_token(wrong_audience)

    def test_https_identity_rotation_outage_and_new_permissions_use_the_same_event(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        tls_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OpsDesk isolated identity endpoint")])
        started = datetime.now(timezone.utc)
        certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(tls_key.public_key())
                       .serial_number(x509.random_serial_number()).not_valid_before(started - timedelta(minutes=1))
                       .not_valid_after(started + timedelta(minutes=10))
                       .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                       .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
                       .sign(tls_key, hashes.SHA256()))
        cert_file, key_file = root / "fixture-ca.pem", root / "fixture-tls.pem"
        cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(tls_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
        old_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        def jwk(key, name):
            return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": name, "alg": "RS256", "use": "sig"}

        state = {"keys": [jwk(old_key, "earlier")], "failure": False}
        requests = []

        class Issuer(BaseHTTPRequestHandler):
            def log_message(self, *_):
                return

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if state["failure"]:
                    self.send_error(503)
                    return
                if self.path == "/.well-known/openid-configuration":
                    data = {"issuer": issuer, "jwks_uri": issuer + "/keys"}
                elif self.path == "/keys":
                    data = {"keys": state["keys"]}
                else:
                    self.send_error(404)
                    return
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Issuer)
        self.addCleanup(server.server_close)
        issuer = f"https://127.0.0.1:{server.server_port}"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        catalog_path = root / "catalog.json"
        catalog_path.write_bytes((ROOT / "examples/pilot-services.json").read_bytes())
        environment = {"NO_PROXY": "127.0.0.1", "TRIAGE_CATALOG": str(catalog_path), "TRIAGE_OIDC_ISSUER": issuer, "TRIAGE_OIDC_AUDIENCE": "triage-api",
                       "TRIAGE_OIDC_CA_FILE": str(cert_file), "TRIAGE_OIDC_TOKEN_TYPE": "at+jwt", "TRIAGE_OIDC_GROUPS_CLAIM": "groups"}
        self.enterContext(patch.dict(os.environ, environment))
        self.addCleanup(oidc_keys.cache_clear)
        now = int(time())

        def authorize(key, kid, groups, *, token_type="at+jwt", **overrides):
            claims = {"sub": "oncall", "iss": issuer, "aud": "triage-api", "exp": now + 120,
                      "iat": now - 20, "groups": groups}
            return {"Authorization": "Bearer " + jwt.encode({**claims, **overrides}, key, algorithm="RS256",
                                                            headers={"kid": kid, "typ": token_type})}

        fixture = FastAPI()
        fixture.include_router(create_team_router(IncidentStore(root / "fixture.sqlite3"), monitor_access))
        client = TestClient(fixture)
        self.addCleanup(client.close)
        old = authorize(old_key, "earlier", ["commerce-oncall"])
        renewal = authorize(new_key, "renewed", ["commerce-oncall"])
        removed = authorize(new_key, "renewed", ["database-oncall"])
        session = "/api/team/session"
        ticks = [1000.0]
        with patch("triage.oidc.monotonic", side_effect=lambda: ticks[0]):
            self.assertEqual(client.get(session, headers=old).status_code, 200)
            self.assertEqual(len(requests), 2)
            created = client.post("/api/team/events", headers=old,
                                  json={"service": "orders/prod/cluster-a/commerce", "question": "核对订单接口延迟"})
            self.assertEqual(created.status_code, 200, created.text)
            event = "/api/team/events/" + created.json()["id"]
            self.assertEqual(client.post(event + "/actions", headers=old, json={"action": "pause"}).json()["state"], "paused")
            expired = authorize(old_key, "earlier", ["commerce-oncall"], exp=now - 1)
            self.assertEqual(client.get(event, headers=expired).status_code, 401)
            other_token_type = authorize(old_key, "earlier", ["commerce-oncall"], token_type="JWT")
            self.assertEqual(client.get(event, headers=other_token_type).status_code, 401)

            state["failure"] = True
            unavailable = client.get(event, headers=renewal)
            self.assertEqual(unavailable.status_code, 503)
            self.assertEqual(unavailable.headers["Retry-After"], str(REFRESH_BACKOFF_SECONDS))
            self.assertEqual(client.get(event, headers=old).json()["state"], "paused")
            self.assertEqual(client.get(event, headers=renewal).status_code, 503)
            self.assertEqual(len(requests), 3)
            ticks[0] += CACHE_SECONDS + 1
            self.assertEqual(client.get(event, headers=old).status_code, 503)
            self.assertEqual(len(requests), 4)

            state.update(keys=[jwk(new_key, "renewed")], failure=False)
            ticks[0] += REFRESH_BACKOFF_SECONDS + 1
            self.assertEqual(client.get(session, headers=renewal).status_code, 200)
            self.assertEqual(client.get(session, headers=old).status_code, 401)
            self.assertEqual(client.get(event, headers=removed).status_code, 404)
            self.assertEqual(client.post(event + "/actions", headers=removed, json={"action": "resume"}).status_code, 404)
            self.assertEqual(client.get(event, headers=renewal).json()["state"], "paused")
            self.assertEqual(client.post(event + "/actions", headers=renewal, json={"action": "resume"}).json()["state"], "queued")
        self.assertTrue(all(authorization is None for _, authorization in requests))

    def test_scoped_progress_is_visible_during_execution_to_authorized_team(self):
        config = catalog()
        scope = config.services[0]
        allowed = Identity("allowed", frozenset({"commerce-oncall"}), time() + 60)
        denied = Identity("denied", frozenset({"database-oncall"}), time() + 60)
        with TemporaryDirectory() as temp:
            store = IncidentStore(Path(temp) / "triage.sqlite3")
            prior = {"pilot_scope": scope.id, "catalog_revision": scope.revision()}
            store.save_run("1" * 32, "ops:" + scope.id, prior)
            with self.assertRaises(PermissionError):
                resolve_request(config, denied, PilotRequest(verify_run="1" * 32), store)
            with patch("triage.web.store", store), patch("triage.web.load_catalog", return_value=config), TestClient(app) as client:
                with observe_flow(store, {scope.id: "ops"}, "调查", lambda _: None, scope=scope.id, actor="allowed") as (emit, flow):
                    emit({"role": "取证员", "operation": "read_ops_signal", "detail": "已读取延迟",
                          "records": [{"id": "O:1", "title": "延迟"}]})
                    url = "/api/monitor/flows/" + flow["id"]
                    with patch("triage.web.check_access_token", return_value=allowed):
                        response = client.get(url)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()["flow"]["state"], "进行中")
                        self.assertEqual(response.json()["events"][0]["records"][0]["id"], "O:1")
                        seq = response.json()["events"][0]["seq"]
                        self.assertEqual(client.get(url, params={"after": seq}).json()["events"], [])
                    with patch("triage.web.check_access_token", return_value=denied):
                        self.assertEqual(client.get(url).status_code, 404)
                        self.assertEqual(client.get("/api/monitor/flows").json(), [])

    def test_replays_public_h100_and_missing_p95(self):
        report = run_replay(ROOT / "examples/h100-pilot-replay.json")
        self.assertTrue(report["passed"], json.dumps(report["checks"], ensure_ascii=False))
        self.assertEqual(report["actual"], "not_recovered")
        self.assertEqual([row["probe"] for row in report["evidence"] if row["passed"] is False], ["engine_p95"])

    def test_terminal_operator_permission_covers_start_resume_and_verification(self):
        config = catalog()
        scope = config.services[0]
        observe = Identity("reader", frozenset({"commerce-observers"}), time() + 60)
        operate = Identity("operator", frozenset({"commerce-oncall"}), time() + 60)
        stale_scope = scope.model_copy(update={"event_operators": {"new-oncall"}})
        changed = config.model_copy(update={"services": [stale_scope, *config.services[1:]]})
        self.assertEqual(scope.revision(), stale_scope.revision())
        with TemporaryDirectory() as temp:
            store = IncidentStore(Path(temp) / "access.sqlite3")
            saved = {"pilot_scope": scope.id, "catalog_revision": scope.revision()}
            store.start_inquiry("1" * 32, saved, {})
            store.save_run("2" * 32, "ops:" + scope.id, saved)
            with (patch("triage.web.store", store), patch("triage.web.load_catalog", return_value=config),
                  patch("triage.pilot_session.load_catalog", return_value=changed),
                  patch("triage.pilot_session.LivePrometheus") as live, TestClient(app) as client):
                with patch("triage.web.check_access_token", return_value=observe):
                    self.assertEqual(client.get("/api/pilot/services").json(),
                                     [{"id": scope.id, "name": scope.name, "can_operate": False}])
                    self.assertFalse(client.get("/api/pilot/catalog").json()["services"][0]["can_operate"])
                    requests = ({"service": scope.id, "question": "check latency"}, {"resume_run": "1" * 32},
                                {"verify_run": "2" * 32})
                    for payload in requests:
                        with self.subTest(payload=payload):
                            response = client.post("/api/pilot/run", json=payload)
                            self.assertEqual(response.status_code, 403)
                            self.assertIn("事件操作权限", response.json()["detail"])
                with patch("triage.web.check_access_token", return_value=operate):
                    response = client.post("/api/pilot/run", json={"service": scope.id, "question": "check latency"})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("权限已失效", json.loads(response.text)["error"])
                live.assert_not_called()
