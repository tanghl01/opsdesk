import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from triage.desk import create_router
from triage.memory import IncidentStore
from triage.retrieval import RUNBOOKS


class DeskSettingsTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"TRIAGE_CATALOG": ""}))
        self.path = Path(folder) / "desk.sqlite3"
        app = FastAPI()
        app.include_router(create_router(IncidentStore(self.path)))
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 13001)))

    def post(self, path, body, status=200):
        response = self.client.post("/api/opsdesk/" + path, json=body)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_saved_strategy_snapshot_and_runbook_scope(self):
        strategy = self.post("settings/strategies", {"name": "Ops", "window": "2m", "baseline_offset": "8m",
                                                     "rounds": 2, "batch_size": 1, "builtins": False})
        self.post("settings/workspace", {"strategy_id": strategy["id"], "refresh_seconds": 5, "landing": "agent"})
        self.post("settings/knowledge", {"name": "unikey", "domain": "monitoring", "body": "unikey", "environment": "prod"})
        term = {"question": "unikey"}
        self.assertEqual(self.post("settings/knowledge/search", term)["matches"], [])
        receiver = self.post("bindings", {"name": "monitor", "job": "scope", "label": "job=scope", "auto_investigate": False})
        service = self.post("services", {"name": "service", "owner": "owner", "environment": "prod",
                                        "bindings": [receiver["id"]], "primary_binding": receiver["id"],
                                        "recovery": [{"probe": "scrape", "threshold": 99, "min_samples": 3}]})
        matches = self.post("settings/knowledge/search", {**term, "service_id": service["id"]})["matches"]
        self.assertEqual([doc["title"] for doc in matches], ["unikey"])
        with patch("triage.desk.Desk.start"):
            event = self.post("incidents", {"question": "unikey", "service_id": service["id"]})
        self.assertEqual(event["window"], "2m")
        self.assertEqual(event["strategy"]["baseline_offset"], "8m")
        self.post("settings/strategies/" + strategy["id"], {"name": "Updated", "window": "3m"})
        result = self.client.get("/api/opsdesk/incidents/" + event["id"]).json()
        self.assertEqual(result["strategy"]["name"], "Ops")

    def test_model_key_is_sealed_and_host_changes_require_reentry(self):
        profile = {"name": "Model", "address": "http://127.0.0.1:8012/v1", "model": "local"}
        secret = "test-value-hidden-in-storage"
        model = self.post("settings/models", {**profile, "api_key": secret})
        self.assertTrue(model["has_key"])
        self.assertNotIn(secret, self.path.read_bytes().decode(errors="ignore"))
        public = self.client.get("/api/opsdesk/settings").json()["models"][0]
        self.assertNotIn("sealed", public)
        self.assertNotIn("api_key", public)
        path = "settings/models/" + model["id"]
        self.post(path, {**profile, "timeout": 10})
        self.post(path, {**profile, "address": "http://127.0.0.1:8013/v1"}, 422)
        self.assertFalse(self.post(path, {**profile, "auth": "none"})["has_key"])

    def test_markdown_import_deduplicates_per_scope_and_searches_environment(self):
        preview = self.post("settings/knowledge/import/preview", {"files": [
            {"filename": "source.md", "text": "---\ntitle: 'Scoped handbook'\n---\n\n# Head\nbatchneedle"},
            {"filename": "bad.txt", "text": "Unsupported"},
            {"filename": "body.markdown", "text": "# From heading\n\nbatchneedle"},
        ]})["files"]
        self.assertEqual(preview[0]["name"], "Scoped handbook")
        self.assertEqual(preview[0]["body"], "# Head\nbatchneedle")
        self.assertIn("error", preview[1])
        self.assertEqual(preview[2]["name"], "From heading")
        binding = self.post("bindings", {"name": "monitor", "job": "scope", "label": "job=scope", "auto_investigate": False})
        service = self.post("services", {"name": "service", "owner": "owner", "environment": "Local",
                                        "bindings": [binding["id"]], "primary_binding": binding["id"],
                                        "recovery": [{"probe": "scrape", "threshold": 99, "min_samples": 3}]})
        source = {"name": preview[0]["name"], "body": preview[0]["body"], "domain": "monitoring",
                  "url": "https://example.org/runbook.md", "license": "Apache-2.0"}
        scoped = {**source, "service_id": service["id"], "environment": "Local"}
        environment_only = {**source, "environment": "local", "name": "Environment handbook"}
        endpoint = "settings/knowledge/import"
        self.post(endpoint, {"documents": [environment_only, {**scoped, "environment": "prod"}]}, 422)
        result = self.post(endpoint, {"documents": [scoped, environment_only, scoped]})
        self.assertEqual(len(result["created"]), 2)
        self.assertEqual(result["skipped"], ["Scoped handbook"])
        term = {"question": "batchneedle"}
        search = "settings/knowledge/search"
        outside = self.post(search, {**term, "environment": "prod"})["matches"]
        self.assertFalse(any(book["id"].startswith("KB:") for book in outside))
        docs = self.post(search, {**term, "environment": " LOCAL "})["matches"]
        self.assertEqual([doc["title"] for doc in docs], ["Environment handbook"])
        self.assertEqual(len(self.post(search, {**term, "service_id": service["id"]})["matches"]), 2)
        self.assertEqual(len(self.post(endpoint, {"documents": [scoped]})["created"]), 0)

    def test_upstream_runbook_is_searchable_without_exposing_scoped_duplicate(self):
        doc = next(item for item in RUNBOOKS if item["id"] == "RB-PROM-TargetDown")
        search = "settings/knowledge/search"
        query = {"question": "TargetDown"}
        self.assertEqual(self.post(search, query)["matches"][0]["id"], doc["id"])
        self.post("settings/knowledge/import", {"documents": [{
            "name": doc["title"], "tags": "TargetDown", "body": doc["body"], "url": doc["url"],
            "domain": "monitoring", "environment": "local",
        }]})
        outside = self.post(search, {**query, "environment": "production"})["matches"]
        self.assertFalse(any(book["url"] == doc["url"] for book in outside))
        inside = self.post(search, {**query, "environment": "local"})["matches"]
        self.assertTrue(inside[0]["id"].startswith("KB:"))

    def test_coverage_reuses_service_binding_and_never_starts_investigation(self):
        receiver = self.post("bindings", {"name": "Monitor", "job": "scope", "label": "job=scope",
                                          "auto_investigate": False, "metric_labels": ["environment=local"]})
        strategy = self.post("settings/strategies", {"name": "Window", "window": "2m", "baseline_offset": "8m"})
        service = self.post("services", {"name": "Service", "owner": "Ops", "environment": "local",
                                        "bindings": [receiver["id"]], "primary_binding": receiver["id"],
                                        "strategy_id": strategy["id"],
                                        "recovery": [{"probe": "scrape", "threshold": 99, "min_samples": 3}]})
        with patch("triage.desk.coverage", return_value={"signal": {"state": "ready"}}) as read, \
                patch("triage.desk.Desk.start") as start:
            response = self.post("investigation/coverage", {"service_id": service["id"], "question": "HTTP 502"})
            self.assertEqual(response["signal"]["state"], "ready")
            binding, selected, job, labels, _, window, offset, _, domains, metric = read.call_args.args
            self.assertEqual(binding["id"], receiver["id"])
            self.assertEqual(selected["id"], service["id"])
            self.assertEqual((job, labels, window, offset, metric),
                             ("scope", {"job": "scope", "environment": "local"}, "2m", "8m", "up"))
            self.assertIn("http", domains)
            self.post("investigation/coverage", {"service_id": service["id"], "job": "other"}, 422)
            start.assert_not_called()
        self.assertEqual(self.client.get("/api/opsdesk/incidents").json(), [])
