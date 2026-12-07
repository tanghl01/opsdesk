import json
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from triage.pilot_readiness import FileProof, Pilot, REPLAY_MINIMUMS, REPORTS, REVIEWS, Review, evaluate


class PilotReadinessTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.start = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.end = self.start + timedelta(days=14)
        self.now = self.end + timedelta(hours=1)
        self.scopes = {f"{name}/prod/east/commerce": name + "-revision" for name in ("orders", "payments", "stock")}
        self.candidate = FileProof(path="candidate.zip", sha256="a" * 64)
        self.pilot = Pilot(name="commerce", environment="company", start=self.start, end=self.end, services=self.scopes,
                           model="approved", prometheus_job="opsdesk", prometheus_instances={"desk:9419"},
                           candidate=self.candidate, submitted_by="operator")
        mocked = patch("triage.pilot_readiness.verify_candidate", return_value="rc8")
        mocked.start()
        self.addCleanup(mocked.stop)

    def proof(self, name, report):
        content = json.dumps(report).encode()
        path = Path(name + ".json")
        (self.root / path).write_bytes(content)
        return FileProof(path=path, sha256=sha256(content).hexdigest())

    def summary(self, **changes):
        return evaluate(self.pilot.model_copy(update=changes), self.root, now=self.now)

    def preflight(self):
        services = []
        for index, (name, revision) in enumerate(self.scopes.items()):
            services.append({"id": name, "scope_revision": revision, "status": "ready",
                             "alert_delivery": {"receivers": [
                                 {"provider": "grafana" if index == 0 else "alertmanager", "proof": "live",
                                  "last_live_at": self.start.timestamp(), "usable": True}
                             ]}})
        return {"kind": "live_intake_preflight", "status": "ready", "release": "rc8", "live_alert_only": True,
                "started_at": self.end.timestamp(), "services": services}

    def latency(self):
        digest = "b" * 64
        return {"status": "passed", "job": "opsdesk", "instances": ["desk:9419"], "collection_issues": [],
                "window": {"start": self.start.isoformat(), "end": self.end.isoformat()},
                "latency": {name: {"status": "passed", "p95_limit_seconds": limit,
                                   "observations": 20, "within_limit_fraction": 1}
                            for name, limit in (("alert_ack", 2), ("first_evidence", 30), ("ui_evidence_display", 3))},
                "first_evidence_coverage": {"status": "passed", "deadline_seconds": 30, "mature_investigations": 20,
                                            "within_limit_fraction": 0.95, "backup_sha256": digest},
                "ui_evidence_coverage": {"status": "passed", "deadline_seconds": 3, "mature_evidence_items": 20,
                                         "within_limit_fraction": 0.95, "backup_sha256": digest}}

    def test_empty_pilot_distinguishes_missing_from_failed(self):
        report = self.summary()
        self.assertEqual(report["status"], "not_ready")
        self.assertEqual(set(report["reports"]), set(REPORTS))
        self.assertTrue(all(row["status"] == "missing" for row in report["reports"].values()))

    def test_preflight_requires_candidate_service_revisions_and_native_delivery(self):
        for change in ("release", "scope_revision", "native_delivery", "outside_trial"):
            with self.subTest(change=change):
                report = self.preflight()
                service = report["services"][0]
                if change == "release":
                    report["release"] = "other"
                elif change == "scope_revision":
                    service["scope_revision"] = "old"
                elif change == "native_delivery":
                    service["alert_delivery"]["receivers"][0]["proof"] = "test"
                else:
                    service["alert_delivery"]["receivers"][0]["last_live_at"] -= 1
                self.assertEqual(self.summary(reports={"preflight": self.proof("preflight", report)})
                                 ["reports"]["preflight"]["status"], "unverified")
        self.assertEqual(self.summary(reports={"preflight": self.proof("preflight", self.preflight())})
                         ["reports"]["preflight"]["status"], "passed")

    def test_slo_rejects_short_window_and_incomplete_display_coverage(self):
        report = self.latency()
        self.assertEqual(self.summary(reports={"latency": self.proof("latency", report)})
                         ["reports"]["latency"]["status"], "passed")
        report["window"]["start"] = (self.start + timedelta(hours=1)).isoformat()
        self.assertEqual(self.summary(reports={"latency": self.proof("latency", report)})
                         ["reports"]["latency"]["status"], "unverified")
        report = self.latency()
        report["ui_evidence_coverage"]["within_limit_fraction"] = 0.90
        report["ui_evidence_coverage"]["status"] = report["status"] = "failed"
        result = self.summary(reports={"latency": self.proof("latency", report)})["reports"]["latency"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["subchecks"]["ui_evidence_coverage"], "failed")

    def test_lab_and_changed_review_block_signoff_even_if_all_reports_pass(self):
        evidence = self.proof("evidence", {"review": "sample"})
        reviews = {name: Review(by="operator", outcome="passed", evidence=evidence) for name in REVIEWS}
        with patch("triage.pilot_readiness.check_report", return_value={"status": "passed"}):
            self.assertEqual(self.summary(reviews=reviews)["status"], "ready_for_signoff")
            self.assertEqual(self.summary(environment="lab", reviews=reviews)["status"], "not_ready")
            (self.root / evidence.path).write_text("changed")
            report = self.summary(reviews=reviews)
            self.assertEqual(report["status"], "not_ready")
            self.assertEqual(report["reviews"]["permissions"]["status"], "unverified")

    def test_rollback_has_to_name_the_exact_candidate_hash(self):
        report = {"status": "passed", "versions": ["rc7", "rc8", "rc7"], "package_sha256": self.candidate.sha256,
                  "rollback_kept_candidate_event": True}
        self.assertEqual(self.summary(reports={"rollback": self.proof("rollback", report)})
                         ["reports"]["rollback"]["status"], "passed")
        report["package_sha256"] = "c" * 64
        self.assertEqual(self.summary(reports={"rollback": self.proof("rollback", report)})
                         ["reports"]["rollback"]["status"], "unverified")

    def test_replay_rejects_the_wrong_model_and_non_attributed_success(self):
        report = {"status": "passed", "mode": "approved_model", "model_name": "approved", "false_recoveries": [],
                  "invalid_replays": [], "unsupported_layers": [],
                  "gates": {key: {"status": "passed", "samples": minimum, "value": target}
                            for key, (minimum, target) in REPLAY_MINIMUMS.items()}}
        self.assertEqual(self.summary(reports={"replay": self.proof("replay", report)})
                         ["reports"]["replay"]["status"], "passed")
        self.assertEqual(self.summary(model="different", reports={"replay": self.proof("replay", report)})
                         ["reports"]["replay"]["status"], "unverified")
        report["gates"]["recorded_model_supported_accuracy"]["value"] = 0.83
        self.assertEqual(self.summary(reports={"replay": self.proof("replay", report)})
                         ["reports"]["replay"]["status"], "unverified")


if __name__ == "__main__":
    unittest.main()
