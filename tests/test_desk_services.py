"""Service routing and recovery-policy regression tests for the live workbench."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from triage.desk import Desk, create_router
from triage.memory import IncidentStore
from triage.pilot_recovery import span_rows


class DeskServicesTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = IncidentStore(Path(temporary.name) / "opsdesk.sqlite3")
        app = FastAPI()
        app.include_router(create_router(self.store))
        self.client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 11111))
        self.prefix = "/api/opsdesk"
        self.binding = self.client.post(self.prefix + "/bindings", json={
            "name": "Orders", "job": "orders-gateway", "label": "service=orders",
            "extra_labels": ["env=production"], "alert_source": "alertmanager",
        }).json()
        self.policy = {"name": "订单接口", "environment": "生产", "cluster": "a", "owner": "交易团队",
                       "bindings": [self.binding["id"]], "primary_binding": self.binding["id"],
                       "recovery": [{"probe": "http_502", "threshold": 1, "min_samples": 500},
                                    {"probe": "http_p95", "threshold": 250, "min_samples": 500}]}

    def test_alert_matches_service_and_retains_original_recovery_policy(self):
        service = self.client.post(self.prefix + "/services", json=self.policy).json()
        conflict = self.client.post(self.prefix + "/services", json={**self.policy, "name": " Another service"})
        self.assertEqual(conflict.status_code, 409)
        envelope = {"status": "firing", "alerts": [{"startsAt": datetime.now(timezone.utc).isoformat(),
                     "fingerprint": "orders-502", "labels": {"service": "orders", "env": "staging", "alertname": "Orders 502"}}]}
        receiver = self.prefix + "/webhook/" + self.binding["id"]
        headers = {"Authorization": "Bearer " + self.binding["token"]}
        with patch.object(Desk, "start") as start:
            self.assertFalse(self.client.post(receiver, json=envelope, headers=headers).json()["matched"])
            envelope["alerts"][0]["labels"]["env"] = "production"
            received = self.client.post(receiver, json=envelope, headers=headers).json()
            event_id = received["incidents"][0]
            duplicate = self.client.post(receiver, json=envelope, headers=headers).json()["incidents"][0]
            self.assertEqual(event_id, duplicate)
            start.assert_called_once()
        policy = {**self.policy, "recovery": [self.policy["recovery"][0], {
            **self.policy["recovery"][1], "threshold": 180}]}
        self.assertEqual(self.client.post(self.prefix + "/services/" + service["id"], json=policy).status_code, 200)
        event = self.client.get(self.prefix + "/incidents/" + event_id).json()
        self.assertEqual(event["service"]["id"], service["id"])
        self.assertEqual(event["service"]["recovery"][1]["threshold"], 250)

    def test_p95_result_remains_failed_even_when_502_has_recovered(self):
        contract = [
            {"id": "V:502", "probe": "http_502", "sample_probe": "http_samples", "baseline": 0.2, "incident": 8.1,
             "min_value": None, "max_value": 1, "min_samples": 500, "baseline_samples": 1000},
            {"id": "V:p95", "probe": "http_p95", "sample_probe": "http_latency_samples", "baseline": 195, "incident": 680,
             "min_value": None, "max_value": 250, "min_samples": 500, "baseline_samples": 1000},
        ]
        samples = [{"probe": "http_502", "current": 0.3}, {"probe": "http_p95", "current": 472.73},
                   {"probe": "http_samples", "current": 1000}, {"probe": "http_latency_samples", "current": 1000}]
        records = span_rows(contract, samples, lambda _: (None, None, None))
        self.assertEqual([(row["passed"], row["upper"]) for row in records], [(True, 1), (False, 250)])
        samples[-1]["current"] = None
        self.assertIsNone(span_rows(contract, samples, lambda _: (None, None, None))[-1]["passed"])

    def test_grafana_uses_the_matched_services_primary_prometheus(self):
        def post(path, payload, headers=None):
            result = self.client.post(self.prefix + path, json=payload, headers=headers)
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        receiver = post("/bindings", {"name": "Grafana", "job": "alert-label-only",
                                      "label": "service=orders", "extra_labels": ["env=production"],
                                      "use_model": False})
        primary = post("/bindings", {"name": "Production Prometheus", "job": "real-orders",
                                     "label": "team=transactions", "alert_source": "manual",
                                     "metric_labels": ["environment=prod", "cluster=east"],
                                     "host": {"address": "https://prometheus.invalid", "auth": "none"}})
        strategy = post("/settings/strategies", {"name": "Orders", "window": "2m", "baseline_offset": "8m"})
        started = datetime.now(timezone.utc) - timedelta(minutes=12)
        alert = {"status": "firing", "alerts": [{"startsAt": started.isoformat(), "fingerprint": "orders",
                 "labels": {"service": "orders", "env": "production", "job": "ignored", "alertname": "Orders 502"}}]}
        route = "/grafana/" + receiver["id"]
        headers = {"Authorization": "Bearer " + receiver["token"]}
        with patch("triage.desk.Thread") as worker:
            unassigned = post(route, alert, headers)["incidents"][0]
            worker.assert_not_called()
            service = post("/services", {**self.policy, "bindings": [receiver["id"], primary["id"]],
                                          "primary_binding": primary["id"], "strategy_id": strategy["id"]})
            alert["alerts"][0]["fingerprint"] = "orders-scoped"
            identifier = post(route, alert, headers)["incidents"][0]
            self.assertEqual(post(route, alert, headers)["incidents"], [identifier])
            worker.assert_called_once()
            operation = worker.call_args.kwargs

        unmatched = self.client.get(self.prefix + "/incidents/" + unassigned).json()
        self.assertEqual(unmatched["intake"]["match"], "unassigned")
        self.assertFalse(unmatched["auto_pending"])
        incident = operation["args"][0]
        self.assertEqual(incident["binding_id"], primary["id"])
        self.assertEqual(incident["intake"]["receiver_id"], receiver["id"])
        self.assertEqual(incident["service"]["id"], service["id"])
        self.assertAlmostEqual(incident["anchor"], started.timestamp() + 120)

        live = Mock(anchor=incident["anchor"], window=120, offset=480)
        live.get_series.side_effect = [[{"value": [0, "3"]}], [{"value": [0, "2"]}],
                                       [{"value": [0, str(incident["anchor"] - 12)]}], [{"value": [0, "2"]}]]
        with patch("triage.desk.live_for", return_value=live) as client, patch(
                "triage.desk.investigate_ops", return_value={"id": "stub", "conclusion": "done", "recommendations": []}) as plan:
            operation["target"](*operation["args"])
        host, window, offset, job = client.call_args.args
        self.assertEqual((host.url(), window, offset, job),
                         ("https://prometheus.invalid", "120s", "480s", "real-orders"))
        labels = {"job": "real-orders", "environment": "prod", "cluster": "east"}
        self.assertEqual(plan.call_args.kwargs["scope"].sources["prometheus"].labels, labels)
        query = live.get_series.call_args_list[0].args[1]
        self.assertIn('up{job="real-orders",environment="prod",cluster="east"}[120s]', query)
        self.assertIsNone(plan.call_args.args[0])
        saved = self.client.get(self.prefix + "/incidents/" + identifier).json()
        self.assertEqual(saved["intake_coverage"]["signal"]["series"], 3)
        self.assertEqual(saved["intake_coverage"]["signal"]["baseline_series"], 2)
        self.assertEqual(saved["intake_coverage"]["signal"]["state"], "degraded")
