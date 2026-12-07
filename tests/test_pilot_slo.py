import json
import tempfile
import unittest
from pathlib import Path

from triage.maintenance import backup_database
from triage.memory import IncidentStore
from triage.pilot_slo import TARGETS, WRITTEN, evaluate, event_coverages
from triage.team_desk import TeamDesk


class PrometheusSamples:
    def __init__(self, *, missing=None, failed_scrape=False, reset=False, gap=False, frontend_within=18):
        self.missing = missing
        self.failed_scrape = failed_scrape
        self.reset = reset
        self.gap = gap
        self.frontend_within = frontend_within

    def get_series(self, endpoint, query, timing, expected):
        name = query.split("{", 1)[0]
        if name == self.missing:
            return []
        if name == "up":
            readings = [1, 0 if self.failed_scrape else 1, 1]
            row = self.row(readings, {})
            row["values"].insert(0, [95, "0"])
            if self.gap:
                del row["values"][2]
            return [row]
        elif name == WRITTEN:
            readings = [8, 60, 100]
        else:
            target = next(target for target in TARGETS.values() if name in (target.count, target.bucket))
            latest = {2: 19, 3: self.frontend_within, 30: 20}[target.seconds] if name == target.bucket else 20
            readings = [117, 125, 117 + latest]
            if self.reset and name == TARGETS["first_evidence"].count:
                readings[-1] = 7
            return [self.row(readings, {target.scope_label: value} if target.scope_label else {})
                    for value in target.scope_values]
        return [self.row(readings, {})]

    @staticmethod
    def row(readings, labels):
        return {"metric": {"job": "opsdesk", "instance": "localhost:9419", **labels},
                "values": [[at, str(value)] for at, value in zip((100, 105, 110), readings)]}


class PilotSloTests(unittest.TestCase):
    def report(self, source, minimum=20, event_backup=None):
        return evaluate(source, "opsdesk", ("localhost:9419",), 100, 110, 5, minimum, event_backup=event_backup)

    def capture(self, rows, *, tracking=70, display=()):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = IncidentStore(folder / "active.sqlite3")
        desk = TeamDesk(store)
        with store.write() as db:
            db.execute("UPDATE team_measurement_epoch SET started=?", (tracking,))
            for index, values in enumerate(rows):
                row = {"id": str(index), "scope": "orders/prod/east/commerce", "state": "complete", **values}
                desk.insert(db, row)
            for index, (written, received) in enumerate(display, start=1):
                db.execute("INSERT INTO team_render_expected VALUES (?,?)", (index, written))
                if received is not None:
                    db.execute("INSERT INTO team_render_receipt VALUES (?,?,?)", (index, received, received - written))
        report = backup_database(store.path, folder / "snapshot.sqlite3")
        path = folder / "backup.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    def test_inclusive_p95_target_and_population_counts(self):
        report = self.report(PrometheusSamples())
        self.assertEqual(report["latency"]["alert_ack"]["status"], "passed")
        self.assertEqual(report["latency"]["alert_ack"]["within_limit_fraction"], 0.95)
        self.assertEqual(report["latency"]["ui_evidence_display"]["status"], "failed")
        self.assertEqual(report["ui_evidence_written"], 92)
        self.assertEqual(report["status"], "failed")

    def test_below_sample_floor_cannot_pass(self):
        report = self.report(PrometheusSamples(), minimum=61)
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(report["latency"]["first_evidence"]["reason"], "too_few_observations")

    def test_missing_threshold_bucket_is_explicit(self):
        name = TARGETS["ui_evidence_display"].bucket
        report = self.report(PrometheusSamples(missing=name))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(report["collection_issues"][0]["reason"], "missing_series")

    def test_failed_scrape_or_reset_prevent_passing(self):
        report = self.report(PrometheusSamples(failed_scrape=True))
        self.assertTrue(all(row["reason"] == "scrape_unavailable" for row in report["latency"].values()))
        report = self.report(PrometheusSamples(gap=True))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(report["collection_issues"][0]["reason"], "scrape_gap")
        report = self.report(PrometheusSamples(reset=True))
        self.assertEqual(report["latency"]["first_evidence"]["reason"], "metric_unavailable")
        self.assertIn("counter_reset", {row["reason"] for row in report["collection_issues"]})

    def test_timely_histogram_does_not_hide_admitted_investigation_without_evidence(self):
        good = {"created": 73, "evidence_requested_at": 100, "first_evidence_at": 103}
        missing = {"created": 79, "evidence_requested_at": 101, "state": "failed"}
        event_backup = self.capture([good] * 18 + [missing] * 2)
        report = self.report(PrometheusSamples(frontend_within=20), event_backup=event_backup)
        self.assertTrue(all(row["status"] == "passed" for row in report["latency"].values()))
        self.assertEqual(report["first_evidence_coverage"]["within_limit_fraction"], 0.90)
        self.assertEqual(report["first_evidence_coverage"]["counts"]["missing"], 2)
        self.assertEqual(report["status"], "failed")

    def test_deadline_is_inclusive_and_later_evidence_cannot_change_earlier_window(self):
        def row(created, observed=None, **values):
            return {"created": created, "evidence_requested_at": created, "first_evidence_at": observed, **values}

        backup = self.capture([row(100, 130), row(100, 131), row(103, 180), row(116), row(130), row(150),
                               row(101, state="pending", evidence_requested_at=None),
                               row(101, state="complete", evidence_requested_at=None)])
        result = event_coverages(backup, 100, 150, 1)["first_evidence_coverage"]
        self.assertEqual(result["counts"], {"within_limit": 1, "late": 1, "missing": 2,
                                           "awaiting_deadline": 1, "untracked": 1})
        self.assertEqual(result["mature_investigations"], 4)
        self.assertEqual(result["reason"], "untracked_investigations")

    def test_partial_tracking_or_old_snapshot_cannot_certify_the_window(self):
        backup = self.capture([], tracking=101)
        self.assertEqual(event_coverages(backup, 100, 150, 1)["first_evidence_coverage"]["reason"], "tracking_window_incomplete")
        metadata = json.loads(backup.read_text(encoding="utf-8"))
        metadata["capture_started_at"] = 149
        backup.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertEqual(event_coverages(backup, 101, 150, 1)["first_evidence_coverage"]["reason"], "backup_does_not_cover_window")
        metadata.update(capture_started_at=150, sha256="0" * 64)
        backup.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            event_coverages(backup, 101, 150, 1)

    def test_timely_paints_cannot_hide_missing_foreground_receipts(self):
        good = {"created": 73, "evidence_requested_at": 100, "first_evidence_at": 103}
        snapshot = self.capture([good] * 20, display=[(100, 103)] * 18 + [(101, None), (104, 160), (108, None)])
        report = self.report(PrometheusSamples(frontend_within=20), event_backup=snapshot)
        coverage = report["ui_evidence_coverage"]
        self.assertEqual(report["latency"]["ui_evidence_display"]["status"], "passed")
        self.assertEqual(report["first_evidence_coverage"]["status"], "passed")
        self.assertEqual(coverage["counts"], {"within_limit": 18, "late": 0, "missing": 2,
                                              "awaiting_deadline": 1, "untracked": 0})
        self.assertEqual(coverage["mature_evidence_items"], 20)
        self.assertEqual(report["status"], "failed")
