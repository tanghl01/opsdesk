import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import PropertyMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from triage.maintenance import backup_database, restore_database, verify_snapshot
from triage.memory import IncidentStore
from triage.pilot import AlertReceiver, Identity, enrollment_database, load_catalog
from triage.team_desk import create_team_router, iso
from triage.team_routing import delivery_revision, route_alert


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "delegated-pilot-services.json"


class TeamEnrollmentTests(TestCase):
    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        self.config = work / "catalog.json"
        self.catalog = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.write_config()
        self.env = self.enterContext(patch.dict(os.environ, {
            "TRIAGE_CATALOG": str(self.config), "TRIAGE_CATALOG_ENROLLMENTS": str(work / "directory.sqlite3"),
            "TRIAGE_COMMERCE_PROM_URL": "http://127.0.0.1:10001", "TRIAGE_COMMERCE_PROM_TOKEN": "metric-secret",
            "TRIAGE_COMMERCE_WEBHOOK_TOKEN": "receiver-secret",
        }))
        self.groups = frozenset({"commerce-oncall"})
        app = FastAPI()
        self.store = IncidentStore(work / "events.sqlite3")
        app.include_router(create_team_router(self.store,
                           lambda: (load_catalog(), Identity("oncall-employee", self.groups, time() + 600))))
        self.client = self.enterContext(TestClient(app))
        self.path = "/api/team/enrollment"
        self.payload = {"profile": "commerce-http-prod", "target": "orders", "name": "订单接口"}

    def write_config(self):
        self.config.write_text(json.dumps(self.catalog), encoding="utf-8")

    def allow_payments_target(self):
        targets = self.catalog["enrollment_profiles"][0]["targets"]
        orders = targets["orders"]
        targets["payments"] = {**orders, "name": "支付接口", "labels": {**orders["labels"], "service": "payments"},
                               "binding": {**orders["binding"], "labels": {"job": "payments-http"}}}
        self.write_config()

    def test_registration_updates_catalog_and_route_together_and_is_retryable(self):
        self.assertEqual(load_catalog().services, [])
        choices = self.client.get(self.path).raise_for_status()
        self.assertNotIn("secret", choices.text)
        self.assertNotIn("TRIAGE_COMMERCE", choices.text)
        self.assertFalse(choices.json()["profiles"][0]["targets"][0]["registered"])
        created = self.client.post(self.path, json=self.payload).raise_for_status().json()
        self.assertEqual(self.client.post(self.path, json=self.payload).raise_for_status().json(), created)
        self.assertEqual(self.client.post(self.path, json={**self.payload, "name": "other"}).status_code, 409)
        catalog = load_catalog()
        scope, = catalog.services
        receiver, = catalog.alert_receivers
        self.assertEqual(scope.id, created["id"])
        self.assertEqual(scope.metric_bindings()["default"].labels, {
            "job": "orders-http", "environment": "prod", "namespace": "commerce", "cluster": "cluster-a",
        })
        route, = receiver.routes
        self.assertEqual(route_alert(receiver, route.labels), ("matched", scope.id))
        self.assertEqual(route_alert(receiver, {**route.labels, "cluster": "another"})[0], "scope_conflict")
        with closing(sqlite3.connect(enrollment_database())) as db:
            self.assertEqual(db.execute("SELECT actor FROM team_enrollment").fetchall(), [("oncall-employee",)])
        self.catalog["enrollment_profiles"] = []
        self.write_config()
        self.assertEqual(load_catalog().services, [])
        self.assertEqual(load_catalog().alert_receivers, [])

    def test_permissions_and_unready_credentials_are_checked_before_writing(self):
        self.groups = frozenset({"commerce-observers"})
        self.assertEqual(self.client.get(self.path).json(), {"profiles": []})
        self.assertEqual(self.client.post(self.path, json=self.payload).status_code, 404)
        self.groups = frozenset({"commerce-oncall"})
        self.assertEqual(self.client.post(self.path, json={**self.payload, "target": "another"}).status_code, 404)
        self.assertEqual(self.client.post(self.path, json={**self.payload, "url": "http://127.0.0.1"}).status_code, 422)
        self.assertEqual(self.client.post(self.path, json=self.payload, headers={"Origin": "https://other.example"}).status_code, 403)
        self.env.pop("TRIAGE_COMMERCE_PROM_TOKEN")
        self.assertIn("只读凭据", self.client.get(self.path).json()["profiles"][0]["targets"][0]["issue"])
        self.assertEqual(self.client.post(self.path, json=self.payload).status_code, 409)
        self.assertEqual(load_catalog().services, [])
        self.assertFalse(enrollment_database().exists())

    def test_registration_preview_prevents_submitting_a_target_after_route_changes(self):
        target = self.client.get(self.path).raise_for_status().json()["profiles"][0]["targets"][0]
        self.assertEqual(target["alert_labels"]["service"], "orders")
        self.assertEqual((target["window"], target["baseline_offset"]), ("5m", "15m"))
        self.assertEqual(next(rule["min_samples"] for rule in target["recovery"] if rule["probe"] == "http_p95"), 100)

        self.catalog["enrollment_profiles"][0]["targets"]["orders"]["labels"]["service"] = "orders-v2"
        self.write_config()
        stale = self.client.post(self.path, json={**self.payload, "revision": target["revision"]})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(load_catalog().services, [])
        updated = self.client.get(self.path).raise_for_status().json()["profiles"][0]["targets"][0]
        self.assertEqual(updated["alert_labels"]["service"], "orders-v2")
        created = self.client.post(self.path, json={**self.payload, "revision": updated["revision"]}).raise_for_status().json()
        self.assertEqual(created["receiver"], "enroll-commerce-http-prod")

    def test_binding_after_registration_does_not_replace_an_existing_onboarding_selection(self):
        self.allow_payments_target()
        first = self.client.post(self.path, json=self.payload).raise_for_status().json()
        second = self.client.post(self.path, json={**self.payload, "target": "payments", "name": "支付接口"}).raise_for_status().json()
        path = "/api/team/onboarding-record"
        attempt = self.client.post(path, json={"action": "start"}).raise_for_status().json()
        bind = {"action": "bind", "attempt": attempt["id"], "service": first["id"], "receiver": first["receiver"], "only_unbound": True}
        selected = self.client.post(path, json=bind).raise_for_status().json()
        self.assertEqual(selected["scope"], first["id"])
        self.assertEqual(self.client.post(path, json=bind).status_code, 200)
        self.assertEqual(self.client.post(path, json={**bind, "service": second["id"]}).status_code, 409)
        self.assertEqual(self.client.get(path).json(), selected)

    def test_second_enrollment_keeps_first_services_legacy_intake_and_instance_group(self):
        self.allow_payments_target()
        first = self.client.post(self.path, json=self.payload).raise_for_status().json()
        service, receiver = first["id"], first["receiver"]
        ready_path = f"/api/team/intake-readiness?service={service}"
        record_path = "/api/team/onboarding-record"
        notify_path = f"/api/team/receivers/{receiver}/webhook"
        headers = {"Authorization": "Bearer receiver-secret"}
        initial = load_catalog().alert_receivers[0]
        self.assertEqual(route_alert(initial, {**initial.routes[0].labels, "service": "payments"}), ("unmatched", None))
        labels = {**initial.routes[0].labels, "alertname": "Orders 502"}
        new_revision = delivery_revision(initial)
        starts = iso(time() - 5)

        def send(fingerprint, labels, *, watch=None):
            return self.client.post(notify_path, headers=headers, params={"intake_watch": watch} if watch else None,
                                    json={"status": "firing", "alerts": [{"fingerprint": fingerprint, "startsAt": starts,
                                                                          "labels": labels}]}).raise_for_status().json()

        def readiness():
            return self.client.get(ready_path).raise_for_status().json()["delivery"]["receivers"][0]

        with patch.object(AlertReceiver, "approved_routes", new_callable=PropertyMock, return_value=()):
            attempt = self.client.post(record_path, json={"action": "start"}).raise_for_status().json()
            self.client.post(record_path, json={"action": "bind", "attempt": attempt["id"], "service": service,
                                                "receiver": receiver}).raise_for_status()
            def coverage_check(*_):
                checked_at = time()
                return {"current": [checked_at - 300, checked_at], "checked_at": checked_at,
                        "recovery_coverage": {"ready": 2, "total": 3}}

            with patch("triage.team_desk.team_coverage", side_effect=coverage_check):
                self.client.post("/api/team/coverage", json={"service": service, "onboarding": True}).raise_for_status()
            watch = self.client.post("/api/team/intake-watch", json={"service": service, "receiver": receiver}).raise_for_status().json()
            send("test", {**labels, "opsdesk_test": "true"}, watch=watch["id"])
            self.assertEqual(send("node-a", {**labels, "instance": "api-a"})["matched"], 1)
            legacy = readiness()
        self.assertNotEqual(legacy["revision"], new_revision)
        self.assertIsNotNone(legacy["last_live_at"])
        self.assertIsNotNone(legacy["last_test_at"])

        self.client.post(self.path, json={**self.payload, "target": "payments", "name": "支付接口"}).raise_for_status()
        current = readiness()
        self.assertEqual(current["revision"], new_revision)
        for key in ("last_live_at", "last_test_at", "latest_event"):
            self.assertEqual(current[key], legacy[key])
        self.assertEqual(current["coverage"], legacy["coverage"])
        self.assertEqual(current["intake_watch"]["id"], watch["id"])
        resumed = self.client.get(record_path).json()
        self.assertTrue(resumed["binding_current"])
        self.assertEqual(resumed["started_at"], attempt["started_at"])
        self.assertEqual(resumed["coverage_check"]["ready"], 2)
        self.assertEqual(send("test", {**labels, "opsdesk_test": "true"}, watch=watch["id"])["status"], "matched")
        self.assertEqual(send("node-b", {**labels, "instance": "api-b"})["grouped"], 1)
        original, = self.client.get("/api/team/events").json()
        self.assertEqual(original["id"], legacy["latest_event"])
        self.assertEqual({item["name"] for item in original["alert_instances"]}, {"api-a", "api-b"})

        self.assertEqual(send("fresh", {**labels, "alertname": "Orders latency"})["matched"], 1)
        candidate = self.client.get(record_path).json()["next_formal_alert"]
        self.assertEqual(candidate["id"], readiness()["latest_event"])
        self.client.post(f"/api/team/events/{candidate['id']}/progress-watch",
                         json={"watch_id": "9" * 32, "visible": True}).raise_for_status()
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT revision,event FROM team_onboarding WHERE id=?",
                                        (attempt["id"],)).fetchone(), (new_revision, candidate["id"]))

        self.catalog["enrollment_profiles"][0]["targets"]["orders"]["labels"]["service"] = "orders-v2"
        self.write_config()
        self.assertIsNone(readiness()["last_live_at"])
        self.assertFalse(self.client.get(record_path).json()["binding_current"])

    def test_enrolled_service_routes_survive_verified_snapshot_and_restore(self):
        self.client.post(self.path, json=self.payload).raise_for_status()
        enrollment = enrollment_database()
        snapshot = enrollment.with_name("backup.sqlite3")
        restored = enrollment.with_name("restored.sqlite3")
        backup = backup_database(enrollment, snapshot, kind="enrollments")
        self.assertEqual(backup["rows"], {"team_enrollment": 1})
        with self.assertRaises(ValueError):
            verify_snapshot(snapshot)
        with self.assertRaises(ValueError):
            restore_database(snapshot, restored, expected_sha256="0" * 64, kind="enrollments")
        self.assertFalse(restored.exists())
        restore_database(snapshot, restored, expected_sha256=backup["sha256"], kind="enrollments")
        self.env["TRIAGE_CATALOG_ENROLLMENTS"] = str(restored)
        self.assertEqual(load_catalog().services[0].name, "订单接口")
        self.assertEqual(load_catalog().alert_receivers[0].id, "enroll-commerce-http-prod")
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("SELECT actor FROM team_enrollment").fetchall(), [("oncall-employee",)])
