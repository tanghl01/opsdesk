"""Regression checks for OpsDesk source selection, authorization, and event routing."""

import base64
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from triage.desk import Desk, create_router
from triage.desk_sources import ALERTS, METRICS, normalize
from triage.desk_setup import GUIDES
from triage.memory import IncidentStore


class DeskSourcesTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = IncidentStore(Path(temporary.name) / "triage.sqlite3")
        app = FastAPI()
        app.include_router(create_router(self.store))
        self.client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 10001))
        self.prefix = "/api/opsdesk"

    def test_scoped_host_credentials_round_trip_without_public_secrets(self):
        profile = {"name": "Production", "job": "orders", "label": "service=orders", "metric_source": "mimir",
                   "host": {"address": "https://metrics.invalid/prometheus/", "auth": "basic",
                            "username": "ops-reader", "secret": "only-in-vault", "tenant": "tenant-a"}}
        created = self.client.post(self.prefix + "/bindings", json=profile)
        self.assertEqual(created.status_code, 200)
        data = created.json()
        self.assertNotIn("only-in-vault", created.text)
        self.assertNotIn("sealed", created.text)
        self.assertNotIn(data["token"], self.client.get(self.prefix + "/bindings").text)
        stored = Desk(self.store).rows("desk_binding")[0]
        self.assertNotIn("only-in-vault", json.dumps(stored))
        self.assertIn("sealed", stored["host"])

        with patch("triage.desk.probe", return_value={"state": "denied", "status": 403, "jobs": []}) as probe:
            report = self.client.post(self.prefix + "/bindings/" + data["id"] + "/test").json()
            host, job = probe.call_args.args
            self.assertEqual(job, "orders")
            self.assertEqual(host.url(), "https://metrics.invalid/prometheus")
            self.assertEqual(host.headers(), {"X-Scope-OrgID": "tenant-a", "Authorization": "Basic b3BzLXJlYWRlcjpvbmx5LWluLXZhdWx0"})
            self.assertEqual(report["status"], 403)

    def test_template_test_notification_does_not_trigger_investigation(self):
        response = self.client.post(self.prefix + "/bindings", json={
            "name": "Zabbix", "job": "orders", "label": "service=orders",
            "alert_source": "zabbix", "auto_investigate": False,
        })
        binding = response.json()
        url = self.prefix + "/webhook/" + binding["id"]
        headers = {"Authorization": "Bearer " + binding["token"]}
        brief = json.loads(binding["test_template"])
        self.assertEqual(self.client.post(url, json=brief).status_code, 401)
        self.assertTrue(self.client.post(url, json=brief, headers=headers).json()["test"])
        self.assertEqual(self.client.get(self.prefix + "/incidents").json(), [])
        brief["labels"].pop("opsdesk_test")
        first = self.client.post(url, json=brief, headers=headers).json()["incidents"]
        second = self.client.post(url, json=brief, headers=headers).json()["incidents"]
        self.assertEqual(first, second)
        incident = self.client.get(self.prefix + "/incidents/" + first[0]).json()
        self.assertEqual(incident["state"], "queued")
        self.assertEqual(incident["binding_id"], binding["id"])
        self.assertEqual(incident["source"], "Zabbix")
        self.assertEqual(self.client.post(self.prefix + "/incidents", json={
            "binding_id": binding["id"], "job": "wrong-job", "question": "Why is the API slow?",
        }).status_code, 422)

    def test_cloudwatch_recovery_identifies_the_original_window(self):
        fired = {"value": "ALARM", "timestamp": "2026-05-12T08:00:00Z"}
        payload = {"region": "us-east-1", "detail": {"alarmName": "Orders 502", "state": fired}}
        first = normalize("aws", payload)[0]
        payload["detail"].update(state={"value": "OK", "timestamp": "2026-05-12T08:20:00Z"}, previousState=fired)
        recovered = normalize("aws", payload)[0]
        self.assertEqual(first["start"], recovered["start"])
        self.assertEqual(recovered["status"], "resolved")

    def test_alert_message_cloud_source_mapping(self):
        azure = {"data": {"essentials": {"alertRule": "Orders API", "monitorCondition": "Fired",
                                         "alertId": "alert", "firedDateTime": "2026-05-12T08:00:00Z"},
                          "customProperties": {"service": "orders"}}}
        self.assertEqual(normalize("azure", azure)[0]["labels"]["service"], "orders")
        gcp = {"incident": {"incident_id": "alert", "state": "open", "started_at": 1778572800,
                            "policy_user_labels": {"service": "orders"}, "policy_name": "Orders API"}}
        self.assertEqual(normalize("gcp", gcp)[0]["status"], "firing")
        self.assertEqual(normalize("gcp", gcp)[0]["labels"]["service"], "orders")

    def test_every_listed_platform_previews_and_accepts_its_documented_format(self):
        self.assertEqual(set(ALERTS), set(GUIDES))
        for provider, (_, _, method, _) in ALERTS.items():
            with self.subTest(provider=provider):
                created = self.client.post(self.prefix + "/bindings", json={
                    "name": provider, "job": "orders", "label": "service=orders", "extra_labels": ["environment=production"],
                    "alert_source": provider, "auto_investigate": False,
                })
                self.assertEqual(created.status_code, 200, created.text)
                data = created.json()
                if method == "none":
                    self.assertNotIn("token", data)
                    continue
                url = self.prefix + "/bindings/" + data["id"]
                before = len(self.client.get(self.prefix + "/incidents").json())
                validated = self.client.post(url + "/preview", json={"payload": data["sample"]})
                self.assertEqual(validated.json()["state"], "accepted", validated.text)
                self.assertEqual(len(self.client.get(self.prefix + "/incidents").json()), before)
                self.assertIsNone(next(row for row in self.client.get(self.prefix + "/bindings").json()
                                       if row["id"] == data["id"])["received"])
                alert = self.client.post(self.prefix + "/webhook/" + data["id"], content=data["sample"].encode(),
                    headers={"Authorization": "Bearer " + data["token"], "Content-Type": "application/json"})
                self.assertEqual(alert.status_code, 200, alert.text)
                self.assertTrue(alert.json()["matched"])
                self.assertEqual(len(alert.json()["incidents"]), 1)

    def test_every_metric_option_can_store_and_test_a_scoped_query_host(self):
        for provider in METRICS:
            with self.subTest(provider=provider):
                config = {"name": provider, "job": "orders", "label": "service=orders", "metric_source": provider,
                          "alert_source": "manual", "host": {"address": "https://metrics.invalid/" + provider},
                          "metric_signal": "http_requests_total"}
                result = self.client.post(self.prefix + "/bindings", json=config)
                self.assertEqual(result.status_code, 200, result.text)
                with patch("triage.desk.probe", return_value={"state": "ready", "jobs": ["orders"]}) as probe:
                    identifier = result.json()["id"]
                    report = self.client.post(self.prefix + "/bindings/" + identifier + "/test")
                    self.assertEqual(report.json()["state"], "ready")
                    host, job, metric = probe.call_args.args
                    self.assertEqual((host.address, job, metric),
                                     ("https://metrics.invalid/" + provider, "orders", "http_requests_total"))

    def test_raw_mapping_preview_basic_auth_and_edit_same_receiver(self):
        config = {"name": "Raw host events", "job": "orders", "label": "service=orders", "extra_labels": ["env=prod"],
                  "alert_source": "zabbix", "delivery": "mapping", "webhook_auth": "basic", "auto_investigate": False,
                  "mapping": {"events": "/events", "name": "/summary", "status": "/phase", "opened": "/timestamp",
                              "identity": "/id", "labels": {"service": "/svc", "env": "/zone"},
                              "firing_values": "1", "resolved_values": "0"}}
        created = self.client.post(self.prefix + "/bindings", json=config).json()
        body = {"events": [{"id": "1", "summary": "orders API", "phase": 1, "timestamp": "1778572800000",
                            "svc": "orders", "zone": "prod"}]}
        url = self.prefix + "/bindings/" + created["id"]
        preview = self.client.post(url + "/preview", json={"payload": json.dumps(body)})
        self.assertEqual(preview.json()["qualified"], 1)
        password = base64.b64encode(("opsdesk:" + created["token"]).encode()).decode()
        headers = {"Authorization": "Basic " + password}
        receiver = self.prefix + "/webhook/" + created["id"]
        self.assertEqual(self.client.post(receiver, json=body, headers=headers).status_code, 200)
        changed = self.client.post(url + "/settings", json={**config, "extra_labels": ["env=stage"]}).json()
        self.assertEqual(changed["id"], created["id"])
        self.assertIsNone(changed["received"])
        self.assertFalse(self.client.post(receiver, json=body, headers=headers).json()["matched"])
        self.assertNotEqual(self.client.post(url + "/rotate", json={}).json()["token"], created["token"])
        self.assertEqual(self.client.post(receiver, json=body, headers=headers).status_code, 401)

    def test_metric_filters_and_credential_cannot_be_carried_to_a_different_host(self):
        config = {"name": "Scoped metrics", "job": "orders", "label": "service=orders",
                  "metric_labels": ["environment=prod", "namespace=commerce"],
                  "host": {"address": "https://prometheus.invalid", "auth": "bearer", "secret": "read-only"}}
        created = self.client.post(self.prefix + "/bindings", json=config).json()
        url = self.prefix + "/bindings/" + created["id"]
        with patch("triage.desk.probe", return_value={"state": "ready", "jobs": ["orders"]}) as probe:
            self.assertEqual(self.client.post(url + "/test").status_code, 200)
            self.assertEqual(probe.call_args.args[3], {"job": "orders", "environment": "prod", "namespace": "commerce"})
        current = {**config, "host": {**config["host"], "secret": ""}}
        self.assertEqual(self.client.post(url + "/settings", json=current).status_code, 200)
        current["host"]["address"] = "https://other.invalid"
        self.assertEqual(self.client.post(url + "/settings", json=current).status_code, 422)
        self.assertEqual(self.client.post(self.prefix + "/bindings", json={**config, "metric_labels": ["job=payments"]}).status_code, 422)
