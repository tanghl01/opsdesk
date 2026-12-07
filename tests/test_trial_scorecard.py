import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from triage.maintenance import backup_database
from triage.memory import IncidentStore
from triage.team_desk import TeamDesk
from triage.team_trial import TrialFeedback, current_feedback, save_feedback
from triage.trial_scorecard import Manifest, score


class ScorecardTests(TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.end = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.start = self.end - timedelta(days=14, hours=1)

    def trial(self, label, provider, count, offset, *, environment="lab"):
        store = IncidentStore(self.work / f"{label}.sqlite3")
        TeamDesk(store)
        reviewed_alerts = []
        scope = label + "/prod/east/platform"
        with store.write() as db:
            for number in range(count):
                identifier = f"{offset + number:032x}"
                created = self.start.timestamp() + 60 + number * 200
                row = {"id": identifier, "created": created, "first_evidence_at": created + 10,
                       "receiver": provider, "source": provider, "scope": scope, "state": "closed",
                       "result_id": "investigation", "verification_id": "verified", "recovery_status": "recovered"}
                TeamDesk.insert(db, row, f"native-{identifier}")
                db.execute("INSERT INTO team_event_audit(event,at,actor,action) VALUES (?,?,?,?)",
                           (identifier, created + 20, "private-operator", "verify"))
                db.execute("INSERT INTO team_trial_feedback(event,actor,outcome,manual_steps,baseline_seconds,updated_at,"
                           "result_id,verification_id) VALUES (?,?,?,?,?,?,?,?)",
                           (identifier, "private-operator", "recovery", "private note", 30, created + 50,
                            row["result_id"], row["verification_id"]))
                reviewed_alerts.append(identifier)
        snapshot = self.work / f"{label}-snapshot.sqlite3"
        backed_up = backup_database(store.path, snapshot)
        return {"team": label, "environment": environment, "start": self.start, "end": self.end,
                "scopes": [scope], "snapshot": snapshot, "snapshot_sha256": backed_up["sha256"],
                "reviewer": "review-1", "reviewed_alerts": reviewed_alerts,
                "onboarding_unassisted": {"started": self.start, "event": reviewed_alerts[0]},
                "followup_unassisted": reviewed_alerts[-1]}

    def test_lab_feedback_never_counts_as_external_evidence(self):
        trial = self.trial("lab", "alertmanager", 2, 1)
        result = score(Manifest.model_validate({"trials": [trial]}), self.work)
        self.assertEqual(result["status"], "awaiting_evidence")
        self.assertEqual(result["counts"]["monitored_incidents"], 0)
        row = result["trials"][0]["events"][0]
        self.assertEqual((row["first_evidence_seconds"], row["time_difference_seconds"]), (10, 20))
        self.assertTrue(row["manual_steps_reported"])
        self.assertNotIn("private", json.dumps(result))

    def test_manual_review_requires_distinct_teams_active_use_and_matching_paid_document(self):
        trials = [self.trial("one", "grafana", 3, 1, environment="external_reviewed"),
                  self.trial("two", "zabbix", 2, 10, environment="external_reviewed")]
        base_report = score(Manifest.model_validate({"trials": trials}), self.work)
        self.assertEqual(base_report["counts"], {"external_teams_two_weeks": 2, "monitored_incidents": 5, "helpful_incidents": 5})
        self.assertEqual(base_report["status"], "awaiting_evidence")
        self.assertFalse(base_report["checks"]["paid_document_for_manual_review"])
        proof = self.work / "test-document.bin"
        proof.write_bytes(b"unit test only")
        record = {"team": "one", "kind": "first_payment", "amount": "1.00", "currency": "CNY",
                  "quote_reference": "quote-test", "evidence_file": proof, "evidence_sha256": sha256(proof.read_bytes()).hexdigest(),
                  "reviewer": "review-1", "recorded_at": self.end}
        manifest = Manifest.model_validate({"trials": trials, "commercial": [record]})
        self.assertEqual(score(manifest, self.work)["status"], "ready_for_manual_review")
        proof.write_bytes(b"different document")
        with self.assertRaisesRegex(ValueError, "校验值不匹配"):
            score(manifest, self.work)

    def test_feedback_is_idempotent_and_expires_when_result_changes(self):
        store = IncidentStore(self.work / "feedback.sqlite3")
        event = {"id": "event", "result_id": "investigation", "verification_id": "verified"}
        feedback = TrialFeedback(outcome="recovery", result_id="investigation", verification_id="verified")
        with store.write() as db:
            original, created = save_feedback(db, event, "operator", feedback)
            self.assertTrue(created)
            self.assertEqual(save_feedback(db, event, "operator", feedback), (original, False))
            self.assertIsNone(current_feedback(db, event, "another"))
            self.assertIsNone(current_feedback(db, {**event, "verification_id": "new"}, "operator"))
