import json
import unittest

import httpx

from triage.pilot_preflight import check_preflight, pilot_server


class PilotPreflightTests(unittest.TestCase):
    scope = "orders/prod/east/commerce"

    def setUp(self):
        self.calls = []
        self.service = {"id": self.scope, "scope_revision": "directory-v1", "can_operate": True,
                        "recovery": [{"probe": "http_502"}], "sources": {"prometheus": {}, "loki": {}}}
        self.coverage = {
            "scope": self.scope, "scope_revision": "directory-v1", "checked_at": 100,
            "current": [40, 100], "baseline": [10, 70], "alert_delivery": {"state": "visible", "receivers": [
                {"id": "orders", "provider": "grafana", "last_live_at": None, "last_test_at": 95,
                 "auto_investigate": True, "credential_configured": True}]},
            "signal": {"state": "ready", "healthy_series": 2, "series": 2}, "metric_targets": [],
            "metrics": [{"probe": "http_502", "state": "ready", "required": True,
                         "instance_coverage": {"ready": 2, "total": 2}}],
            "sources": [{"source": "loki", "state": "empty"}],
            "address": "http://internal.example.invalid", "labels": {"private_label": "not-for-summary"},
        }

    def report(self, scopes=None, *, remote_health=200, release_digests=(), **options):
        digests = iter(release_digests)

        def answer(request):
            self.calls.append(request)
            if request.url.path == "/api/team/health":
                health = {"status": "ready", "mode": "team", "release": "demo"}
                if sha256 := next(digests, None):
                    health["release_manifest_sha256"] = sha256
                return httpx.Response(remote_health, json=health)
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"status": "ready", "mode": "team", "release": "demo"})
            if request.url.path == "/api/team/session":
                return httpx.Response(200, json={"authenticated": True})
            if request.url.path == "/api/pilot/catalog":
                return httpx.Response(200, json={"services": [self.service]})
            self.assertEqual(request.url.path, "/api/team/coverage")
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {"service": self.scope})
            return httpx.Response(200, json=self.coverage)

        with httpx.Client(base_url="https://opsdesk.example.invalid", transport=httpx.MockTransport(answer)) as client:
            return check_preflight(client, scopes or [self.scope], **options)

    def test_authenticated_health_uses_gateway_and_only_falls_back_for_legacy_route(self):
        self.assertEqual(self.report()["status"], "ready")
        self.assertNotIn("/healthz", [call.url.path for call in self.calls])
        self.calls.clear()
        self.assertEqual(self.report(remote_health=404)["status"], "ready")
        self.assertEqual([call.url.path for call in self.calls[:2]], ["/api/team/health", "/healthz"])
        for status in (401, 403, 503):
            self.calls.clear()
            self.assertEqual(self.report(remote_health=status)["reason"], f"http_{status}")
            self.assertEqual([call.url.path for call in self.calls], ["/api/team/health"])

    def test_preflight_rechecks_release_manifest_after_reading_coverage(self):
        digest = "a" * 64
        stable = self.report(release_digests=[digest, digest])
        self.assertEqual(stable["status"], "ready")
        self.assertEqual(stable["release_manifest_sha256"], digest)
        self.assertEqual(self.calls[-1].url.path, "/api/team/health")
        changed = self.report(release_digests=[digest, "b" * 64])
        self.assertEqual(changed["status"], "not_ready")
        self.assertEqual(changed["reason"], "release_changed_during_preflight")
        self.assertEqual(changed["release"], "demo")

    def test_test_delivery_does_not_count_as_live_and_missing_provider_is_visible(self):
        proof = self.report(since=90)
        self.assertEqual(proof["status"], "ready")
        self.assertEqual(proof["verified_alert_providers"], ["grafana"])
        self.assertEqual(proof["services"][0]["alert_delivery"]["receivers"][0]["proof"], "test")
        serialized = json.dumps(proof)
        self.assertNotIn("internal.example.invalid", serialized)
        self.assertNotIn("private_label", serialized)
        self.assertEqual(self.report(since=96)["status"], "not_ready")
        self.assertEqual(self.report(since=90, live_only=True)["status"], "not_ready")
        self.assertEqual(self.report(required_providers=["alertmanager"])["missing_alert_providers"], ["alertmanager"])
        self.coverage["alert_delivery"]["receivers"][0]["last_live_at"] = 96
        self.assertEqual(self.report(since=96, live_only=True)["status"], "ready")

    def test_failed_scrape_is_blocking_even_when_stored_metrics_are_readable(self):
        self.coverage["signal"].update(state="down", healthy_series=0)
        row, = self.report()["services"]
        self.assertEqual(row["status"], "not_ready")
        self.assertEqual(row["scrape_failures"], ["default"])
        self.assertEqual(row["recovery_checks"][0]["state"], "ready")
        self.coverage["signal"].update(state="ready", healthy_series=2)
        self.coverage["metrics"][0]["state"] = "low_samples"
        self.assertEqual(self.report()["status"], "not_ready")
        self.coverage["metrics"][0]["state"] = "ready"
        self.coverage["scope_revision"] = "directory-v2"
        self.assertEqual(self.report()["services"][0]["reason"], "scope_configuration_changed")

    def test_native_primary_metric_sources_are_not_required_as_auxiliary_sources(self):
        for source in ("zabbix", "cloudwatch"):
            with self.subTest(source=source):
                self.service["sources"] = {source: {}, "loki": {}}
                report = self.report()
                self.assertEqual(report["status"], "ready")
                self.assertEqual(report["services"][0]["auxiliary_sources"], {"loki": "empty"})

    def test_release_and_role_validation_stop_before_active_monitoring(self):
        self.assertEqual(self.report(expected_release="another")["reason"], "release_mismatch")
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        self.service["can_operate"] = False
        accessible, hidden = self.report([self.scope, "orders/dev/east/commerce"])["services"]
        self.assertEqual(accessible["reason"], "event_operator_required")
        self.assertEqual(hidden["reason"], "not_in_authorized_catalog")
        self.assertFalse(any(request.method == "POST" for request in self.calls))
        for unsafe in ("http://remote.invalid", "https://user:pw@opsdesk.invalid", "https://opsdesk.invalid/#key"):
            with self.assertRaises(ValueError):
                pilot_server(unsafe)
