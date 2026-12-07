import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_core.messages import AIMessage

from triage.pilot_acceptance import Dataset, PilotCase, evaluate, load_cases, load_dataset, score_case, summarize
from triage.pilot_replay import IncidentReplay, load_replay, references_valid, replay_case
from triage.team_replay_export import anonymous_instance_evidence

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class PilotAcceptanceTests(unittest.TestCase):
    def test_query_basis_references_exact_readings_already_observed(self):
        reading = {"id": "O:1", "title": "首字延迟", "source": "orders/prod/east/app", "unit": "ms",
                   "baseline": 100, "current": 190}
        observed = {"operation": "read_ops_signal", "records": [reading]}
        basis = {"directions": [{"support": ["O:1"], "counter": []}], "context": [], "missing_samples": [],
                 "readings": [dict(reading)]}
        planned = {"operation": "select_ops_probes", "query_basis": basis}
        report = {"evidence": [reading], "citations": ["O:1"], "trace": [observed, planned]}
        self.assertTrue(references_valid(report))
        self.assertFalse(references_valid({**report, "trace": [planned, observed]}))
        basis["readings"][0]["current"] = 90
        self.assertFalse(references_valid(report))

    def test_public_experiment_and_fixture_cannot_pass_corporate_sample_gate(self):
        dataset = Dataset.model_validate_json((EXAMPLES / "pilot-acceptance.json").read_text(encoding="utf-8"))
        report = evaluate(dataset, EXAMPLES)
        self.assertEqual(report["status"], "insufficient_samples")
        self.assertEqual(report["origins"], {"recorded": 0, "public_experiment": 1, "fixture": 1})
        self.assertEqual(report["gates"]["false_recoveries"]["samples"], 0)
        self.assertEqual(report["recovery_sample_counts"], {"recorded_original_adverse": 0,
                                                            "other_original_adverse": 2,
                                                            "synthetic_missing_variants": 2})
        self.assertEqual(report["false_recoveries"], [])
        self.assertEqual(report["invalid_replays"], [])
        counter = report["cases"][1]["counterexample"]
        self.assertTrue(counter["passed"])
        self.assertGreater(counter["counter_round"], counter["initial_round"])
        public = report["cases"][0]
        self.assertEqual(public["layer"], "inference")
        self.assertEqual(public["recovery"], "not_recovered")

    def test_directory_loads_downloaded_manifest_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for case_id in ("p01", "p02"):
                record = {"id": case_id, "incident_id": "ev-" + case_id, "origin": "recorded",
                          "expected_layers": [], "replay": case_id + ".json"}
                (root / (case_id + "-manifest.json")).write_text(json.dumps({"cases": [record]}), encoding="utf-8")
            (root / "p01.json").write_text("replay data is not a manifest", encoding="utf-8")
            dataset, relative = load_dataset(root)
        self.assertEqual(relative, root)
        self.assertEqual([case.id for case in dataset.cases], ["p01", "p02"])

    def test_one_false_recovery_fails_even_when_the_suite_is_below_minimum(self):
        case = json.loads((EXAMPLES / "h100-pilot-replay.json").read_text(encoding="utf-8"))
        case["scope"]["recovery"][1]["max_value"] = 1200
        with TemporaryDirectory() as directory:
            path = Path(directory) / "false-recovery.json"
            path.write_text(json.dumps(case), encoding="utf-8")
            dataset = Dataset(cases=[PilotCase(id="false", incident_id="fixture", origin="fixture", replay=path.name)])
            report = evaluate(dataset, path.parent)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["false_recoveries"], ["false/original"])
        self.assertEqual(report["gates"]["false_recoveries"]["status"], "failed")

    def test_duplicate_windows_and_fixture_origin_relabel_are_rejected(self):
        original = PilotCase(id="a", incident_id="a", origin="public_experiment", replay="h100-pilot-replay.json")
        copy = original.model_copy(update={"id": "b", "incident_id": "b"})
        with self.assertRaisesRegex(ValueError, "观测窗口重复"):
            load_cases(Dataset(cases=[original, copy]), EXAMPLES)
        disguised = original.model_copy(update={"origin": "recorded", "replay": "pilot-counterevidence.json"})
        with self.assertRaisesRegex(ValueError, "合成来源"):
            load_cases(Dataset(cases=[disguised]), EXAMPLES)
        with self.assertRaisesRegex(ValueError, "真实来源标识"):
            load_cases(Dataset(cases=[original.model_copy(update={"origin": "recorded"})]), EXAMPLES)
        with TemporaryDirectory() as directory:
            path = Path(directory) / original.replay
            case = load_replay(EXAMPLES / original.replay)
            path.write_text(case.model_copy(update={"source": "team-capture:another-incident"}).model_dump_json(), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "事故编号一致"):
                load_cases(Dataset(cases=[original.model_copy(update={"origin": "recorded"})]), path.parent)

    def test_review_is_bound_to_the_exact_output_and_measurements(self):
        case = load_replay(EXAMPLES / "h100-pilot-replay.json")
        item = PilotCase(id="unit", incident_id="unit", origin="recorded", replay="fixture.json",
                         expected_layers=["inference"])
        case = case.model_copy(update={"source": f"recorded:{item.incident_id}"})
        scored = score_case(item, case, None)
        review = {
            "report_sha256": scored["report_sha256"], "reviewer": "unit-reviewer", "actionable": True,
            "paired": {"measurement_ref": "recorded-by-reviewer", "manual_first_evidence_seconds": 50,
                       "opsdesk_first_evidence_seconds": 25, "manual_repeat_queries": 8, "opsdesk_repeat_queries": 4},
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / item.replay
            path.write_text(case.model_dump_json(), encoding="utf-8")
            matched = PilotCase.model_validate({**item.model_dump(), "review": review})
            report = evaluate(Dataset(cases=[matched]), path.parent)
            self.assertEqual(report["gates"]["actionable_reports"]["samples"], 1)
            self.assertEqual(report["gates"]["first_evidence_speedup"]["value"], 0.5)
            self.assertEqual(report["gates"]["repeat_query_reduction"]["value"], 0.5)
            changed = PilotCase.model_validate({**item.model_dump(), "review": {**review, "report_sha256": "0" * 64}})
            report = evaluate(Dataset(cases=[changed]), path.parent)
            self.assertEqual(report["cases"][0]["review_status"], "unmatched")
            self.assertEqual(report["gates"]["actionable_reports"]["samples"], 0)

    def test_recorded_adverse_gate_uses_original_incidents_and_controls_can_still_fail_it(self):
        def result(identifier, origin="recorded", original=True, outcome="insufficient", model_calls=0):
            adverse = ([{"scenario": "original", "observed": outcome}] if original else []) + [
                {"scenario": "missing", "observed": "insufficient"}]
            return {"id": identifier, "origin": origin, "expected_layers": ["inference"], "correct_layer": True,
                    "layer": "inference", "counterexample": None, "review": None, "model": "local",
                    "model_query_calls_ok": model_calls, "checks": {"values": True}, "adverse": adverse}

        rows = [result(str(index)) for index in range(29)] + [result("synthetic", "fixture", model_calls=1),
                                                             result("only-variant", original=False)]
        incomplete = summarize(rows, model_enabled=True)
        self.assertEqual(incomplete["gates"]["false_recoveries"]["samples"], 29)
        self.assertEqual(incomplete["gates"]["false_recoveries"]["status"], "insufficient_samples")
        self.assertEqual(incomplete["gates"]["approved_model_exercised"]["status"], "insufficient_samples")
        self.assertEqual(incomplete["recovery_sample_counts"]["synthetic_missing_variants"], 31)
        rows.append(result("qualified", model_calls=1))
        complete = summarize(rows, model_enabled=True)
        self.assertEqual(complete["gates"]["false_recoveries"]["status"], "passed")
        self.assertEqual(complete["gates"]["approved_model_exercised"]["samples"], 1)
        self.assertEqual(complete["recorded_model_coverage"]["accuracy_after_successful_model_selection"], 1)
        rows.append(result("wrong", "public_experiment", outcome="recovered"))
        wrong = summarize(rows, model_enabled=True)
        self.assertEqual(wrong["false_recoveries"], ["wrong/original"])
        self.assertEqual(wrong["gates"]["false_recoveries"]["status"], "failed")

    def test_rules_and_unrelated_model_selection_cannot_pass_attributed_gates(self):
        rows = [{"id": str(index), "origin": "recorded", "expected_layers": ["inference"], "layer": "inference",
                 "correct_layer": True, "review": None, "model": "local_fallback", "checks": {"values": True},
                 "adverse": [], "model_query_calls_ok": int(index < 2), "model_selected_support_ids": ["O:1"] if index == 0 else [],
                 "counterexample": {"passed": True, "model_selected_counterexample": False} if index < 10 else None,
                 "rules_baseline": {"correct_layer": True}} for index in range(60)]
        report = summarize(rows, model_enabled=True)
        self.assertEqual(report["gates"]["recorded_layer_accuracy"]["value"], 1.0)
        self.assertEqual(report["recorded_model_coverage"]["with_model_selected_support"], 1)
        self.assertEqual(report["gates"]["recorded_model_supported_accuracy"]["value"], 1 / 60)
        self.assertEqual(report["gates"]["recorded_model_supported_accuracy"]["status"], "failed")
        self.assertEqual(report["gates"]["recorded_model_counterevidence"]["status"], "failed")
        self.assertEqual(report["recorded_rules_comparison"], {"paired": 60, "rules_accuracy": 1.0, "pipeline_accuracy": 1.0})
        for row in rows[:51]:
            row.update(model_query_calls_ok=1, model_selected_support_ids=["O:1"])
        for row in rows[:9]:
            row["counterexample"]["model_selected_counterexample"] = True
        report = summarize(rows, model_enabled=True)
        self.assertEqual(report["gates"]["recorded_model_supported_accuracy"]["status"], "passed")
        self.assertEqual(report["gates"]["recorded_model_supported_accuracy"]["value"], .85)
        self.assertEqual(report["gates"]["recorded_model_counterevidence"]["status"], "passed")
        self.assertEqual(report["gates"]["recorded_model_counterevidence"]["value"], .9)

    def test_model_selected_support_and_counterevidence_are_traced_to_reads(self):
        case = json.loads((EXAMPLES / "pilot-counterevidence.json").read_text(encoding="utf-8"))
        case["scope"]["recovery"] = [case["scope"]["recovery"][1]]
        case.update(expected="recovered", expected_failed=[], omit_current=[], expected_when_missing=None)

        class Model:
            model_name = "fixture-evidence-planner"

            def bind_tools(self, tools, *, tool_choice):
                self.tool = tools[0].name
                return self

            def invoke(self, messages):
                data = json.loads(messages[-1].content)
                if "available" not in data:
                    return AIMessage(content="")
                devices = {probe: key for key, (_, probe) in data["available"].items()}
                preferred = [devices[key] for key in ("engine_p95", "engine_samples") if key in devices]
                if not preferred:
                    preferred = [devices.get("engine_ready") or next(iter(devices.values()))]
                return AIMessage(content="", tool_calls=[{"name": self.tool, "id": "select-probe",
                    "args": {"probes": preferred, "reason": "Check the engine and its supporting sample count"}}])

        annotation = {"layer": "inference", "probe": "engine_ready"}
        item = PilotCase(id="trace", incident_id="trace", origin="fixture", replay="trace.json",
                         expected_layers=["inference"], counterexample=annotation)
        with TemporaryDirectory() as directory:
            path = Path(directory) / item.replay
            path.write_text(json.dumps(case), encoding="utf-8")
            report = evaluate(Dataset(cases=[item]), path.parent, Model())
        case_result, = report["cases"]
        self.assertEqual(report["model_name"], Model.model_name)
        self.assertTrue(case_result["correct_layer"])
        self.assertTrue(case_result["counterexample"]["model_selected_counterexample"])
        by_id = {row["id"]: row["probe"] for row in case_result["report"]["evidence"]}
        self.assertIn("engine_p95", {by_id[key] for key in case_result["model_selected_support_ids"]})
        self.assertEqual(case_result["rules_baseline"]["layer"], "inference")
        self.assertFalse(case_result["rules_baseline"]["counterexample"]["model_selected_counterexample"])

    def test_replay_preserves_denied_probe_and_recovery_becomes_insufficient(self):
        case = json.loads((EXAMPLES / "h100-pilot-replay.json").read_text(encoding="utf-8"))
        case["observations"]["engine_p95"][2] = None
        case["read_outcomes"] = {"engine_p95": ["ready", "ready", "denied"]}
        case.update(expected="insufficient", expected_pending=["engine_p95"], expected_failed=[],
                    omit_current=[], expected_when_missing=None)
        replay = replay_case(IncidentReplay.model_validate(case))
        self.assertTrue(replay["passed"], replay["checks"])
        self.assertEqual(replay["actual"], "insufficient")
        row = next(entry for entry in replay["verification"]["evidence"] if entry["probe"] == "engine_p95")
        self.assertEqual(row["read_status"]["current"], "denied")
        self.assertIsNone(row["passed"])

    def test_replay_keeps_aggregate_and_instance_recovery_distinct(self):
        case = json.loads((EXAMPLES / "h100-pilot-replay.json").read_text(encoding="utf-8"))
        case["scope"]["recovery"] = [{"probe": "http_502", "sample_probe": "http_samples", "min_samples": 10,
                                      "max_value": 1, "per_instance": True}]
        case["observations"] = {"http_502": [0, 2, .1], "http_samples": [1000, 1000, 1000]}
        ratio = {"instance": "private-host", "baseline": 0, "current": 9}
        samples = {"instance": "private-host", "baseline": 30, "current": 30}
        state = {"baseline": "ready", "current": "ready"}
        case.update(anonymous_instance_evidence({"instances": [ratio], "instance_samples": [samples],
                    "instance_read_status": state, "instance_sample_status": state},
                    {"instances": [{**ratio, "current": 5}], "instance_samples": [samples],
                     "instance_read_status": state, "instance_sample_status": state}))
        case.update(question="订单 502", expected="not_recovered", expected_failed=["http_502"], expected_pending=[],
                    omit_current=[], expected_when_missing=None)
        replay = replay_case(IncidentReplay.model_validate(case))
        self.assertTrue(replay["passed"], replay["checks"])
        row, = replay["verification"]["evidence"]
        self.assertIs(row["aggregate_passed"], True)
        self.assertIs(row["instance_recovery"]["passed"], False)
        self.assertNotIn("private-host", json.dumps(row))

    def test_replay_keeps_a_missing_scrape_instance_pending_when_aggregate_recovers(self):
        case = json.loads((EXAMPLES / "h100-pilot-replay.json").read_text(encoding="utf-8"))
        case["scope"]["recovery"] = [{"probe": "scrape", "sample_probe": "scrape_samples", "min_samples": 3,
                                      "min_value": 99, "per_instance": True}]
        case["observations"] = {"scrape": [100, 50, 100], "scrape_samples": [40, 40, 20]}
        case["scrape_instances"] = {
            "values": {"instance-1": [100, 100, 100], "instance-2": [100, 0, None]},
            "samples": {"instance-1": [20, 20, 20], "instance-2": [20, 20, None]},
            "outcomes": {"ratio": ["ready", "ready", "ready"], "samples": ["ready", "ready", "ready"]},
        }
        case.update(question="订单实例掉线", expected="insufficient", expected_failed=[], expected_pending=["scrape"],
                    omit_current=[], expected_when_missing=None)
        replay = replay_case(IncidentReplay.model_validate(case))
        self.assertTrue(replay["passed"], replay["checks"])
        row, = replay["verification"]["evidence"]
        self.assertIs(row["aggregate_passed"], True)
        self.assertIsNone(row["instance_recovery"]["passed"])
        self.assertEqual(row["instance_recovery"]["items"][1]["incident"], 0)
        self.assertIsNone(row["instance_recovery"]["items"][1]["current"])

    def test_replay_does_not_override_a_services_zero_model_budget(self):
        case = json.loads((EXAMPLES / "h100-pilot-replay.json").read_text(encoding="utf-8"))
        case["scope"]["alert_investigation"] = {"max_model_calls": 0}

        class UnexpectedModel:
            def bind_tools(self, *args, **kwargs):
                raise AssertionError("The service allows no model calls.")

        replay = replay_case(IncidentReplay.model_validate(case), UnexpectedModel())
        self.assertEqual(replay["model"], "local")
        self.assertEqual(replay["model_calls"], [])
