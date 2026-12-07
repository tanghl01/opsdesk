import json
from unittest import TestCase

from triage.diagnosis import Candidate, diagnosis_candidates, evidence_plan, overlapping_slowdowns, validate_report


class ReportValidationTests(TestCase):
    def setUp(self):
        self.candidates = [
            Candidate("replicas", "gateway_queue", {"id": "F1", "instance": "replica-a", "start": 100, "end": 120,
                                                    "values": {"gateway_ms": 210.75}}, ["W:w_a"], ["gateway"]),
            Candidate("replicas", "gateway_queue", {"id": "F2", "instance": "replica-b", "start": 110, "end": 125,
                                                    "values": {"gateway_ms": 300}}, ["W:w_b"], ["gateway"]),
        ]

    def validate(self, findings):
        return validate_report(json.dumps({"findings": findings}), self.candidates)

    def test_two_findings_may_be_prioritized_in_either_order(self):
        findings = evidence_plan(self.candidates)
        findings.reverse()
        self.assertEqual(self.validate(findings), findings)

    def test_rejects_wrong_instance_time_value_and_action(self):
        for key, value in {"instance": "replica-b", "start": 99, "end": 123,
                           "values": {"gateway_ms": 210}, "actions": ["backend"]}.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                findings = evidence_plan(self.candidates)
                findings[0][key] = value
                self.validate(findings)

    def test_rejects_omitting_or_duplicating_an_affected_replica(self):
        first, second = evidence_plan(self.candidates)
        for incomplete in ([first], [first, first], [first, second, second]):
            with self.subTest(incomplete=incomplete), self.assertRaisesRegex(ValueError, "定位项"):
                self.validate(incomplete)


class SlowdownOverlapTests(TestCase):
    def test_touching_endpoints_do_not_establish_shared_degradation(self):
        self.assertEqual(overlapping_slowdowns({"replica-a": {"periods": [{"start": 100, "end": 120}]},
                                                "replica-b": {"periods": [{"start": 120, "end": 140}]}}), [])

    def test_records_only_the_overlapping_interval(self):
        self.assertEqual(overlapping_slowdowns({"replica-a": {"periods": [{"start": 100, "end": 130}]},
                                                "replica-b": {"periods": [{"start": 120, "end": 140}]}}),
                         [{"instances": ["replica-a", "replica-b"], "start": 120, "end": 130}])


class WindowPressureTests(TestCase):
    def test_window_pressure_locates_prefill_when_histogram_buckets_are_coarse(self):
        rows = {
            "I:coverage": {"kind": "instance_coverage", "current_start": 100, "current_end": 200},
            "I:i_a": {"id": "I:i_a", "kind": "instance_comparison", "instance": "worker0",
                      "slowdown": True, "baseline_ttft": 210, "current_ttft": 470},
            "P:p_a": {"id": "P:p_a", "kind": "instance_pressure", "instance": "worker0", "start": 100, "end": 200,
                      "windows": {"baseline": {"arrivals": 96, "engine_mean_ms": 0.01, "prefill_ms": 285, "prefill_mean_ms": 46},
                                  "current": {"arrivals": 96, "engine_mean_ms": 5.60, "prefill_ms": 288, "prefill_mean_ms": 131}}},
        }
        candidate, = diagnosis_candidates({"bench": rows})
        self.assertEqual(candidate.issue, "prefill")
        self.assertEqual(candidate.citations, ["I:i_a", "P:p_a"])
        self.assertEqual(candidate.actions, ["prefill"])
        self.assertEqual(candidate.fact["values"]["prefill_mean_ms"], 131)
        rows["P:p_a"]["end"] = 201
        candidate, = diagnosis_candidates({"bench": rows})
        self.assertEqual(candidate.issue, "ttft")
