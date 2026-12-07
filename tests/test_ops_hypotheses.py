import unittest

from langchain_core.messages import AIMessage

from triage.ops_hypotheses import verify_batch
from triage.ops_workflow import hypotheses, measurements, prioritize, select_probes
from triage.pilot_recovery import recovery_preview, span_rows


def observation(identifier, probe, before, after, *, source="inference/prod/cluster/llm", end=900):
    return {"id": identifier, "source": source, "probe": probe, "baseline": before, "current": after,
            "start": end - 60, "end": end, "baseline_start": end - 360, "baseline_end": end - 300}


class Planner:
    def __init__(self, reply):
        self.reply = reply

    def bind_tools(self, tools, *, tool_choice):
        self.tool = tools[0].name
        return self

    def invoke(self, messages):
        return AIMessage(content="", tool_calls=[{"name": self.tool, "args": self.reply, "id": "call"}])


class HypothesisTests(unittest.TestCase):
    def test_counterevidence_applies_only_to_measured_stage_and_requires_enough_samples(self):
        rows = [
            observation("O:1", "arrival_rps", 100, 230),
            observation("O:2", "itl_p95", 35, 34),
            observation("O:3", "itl_samples", 50, 48),
            observation("O:4", "ttft", 200, 1100),
            observation("O:5", "ttft_samples", 90, 80),
            observation("O:6", "prefill_p95", 80, 400),
            observation("O:7", "prefill_samples", 75, 2),
        ]
        state = {"domains": ["inference"], "runbooks": [], "evidence": rows}
        by_domain = {item["domain"]: item for item in hypotheses(state)}
        self.assertEqual(by_domain["first_token"]["kind"], "impact")
        self.assertEqual(by_domain["first_token"]["support"], ["O:4"])
        self.assertEqual(by_domain["traffic"]["support"], ["O:1"])
        self.assertEqual(by_domain["traffic"]["counter"], [])
        self.assertEqual(by_domain["decode"]["counter"], ["O:2"])
        self.assertEqual(by_domain["prefill"]["status"], "unverified")
        self.assertEqual(by_domain["prefill"]["gaps"][0]["reason"], "low_samples")
        rows[-1] = observation("O:7", "prefill_samples", 75, 50, end=960)
        by_domain = {item["domain"]: item for item in hypotheses(state)}
        self.assertEqual(by_domain["prefill"]["gaps"][0]["reason"], "missing_samples")
        rows[-1] = observation("O:7", "prefill_samples", 75, 50)
        by_domain = {item["domain"]: item for item in hypotheses(state)}
        self.assertEqual(by_domain["prefill"]["support"], ["O:6"])

    def test_model_references_and_rationale_checked_for_selected_monitoring_scope(self):
        state = {"domains": ["inference"], "runbooks": [], "evidence": [
            observation("O:1", "arrival_rps", 25, 60),
            observation("O:2", "prefill_p95", 150, 600),
            observation("O:3", "prefill_samples", 40, 40),
            observation("O:4", "ttft", 200, 1200),
            observation("O:5", "ttft_samples", 40, 40),
        ]}
        candidate = {"id": "O:6", "job": state["evidence"][0]["source"], "probe": "cache_reuse"}
        proposal = {"probes": ["O:6"], "reason": "自由文本未经核验 9999", "focus": ["prefill"], "evidence": ["O:2"]}
        selection, reason, basis = select_probes(Planner(proposal), "首字变慢", [], [candidate], state)
        self.assertEqual(selection, [candidate])
        self.assertIn("[O:2]", reason)
        self.assertNotIn("9999", reason)
        direction, = basis["directions"]
        self.assertEqual((direction["domain"], direction["support"], direction["counter"]), ("prefill", ["O:2"], []))
        self.assertEqual(basis["readings"], [{"id": "O:2", "source": candidate["job"], "baseline": 150, "current": 600}])
        with self.assertRaisesRegex(ValueError, "无法支撑"):
            select_probes(Planner({**proposal, "evidence": ["O:1"]}), "首字变慢", [], [candidate], state)
        with self.assertRaisesRegex(ValueError, "无法支撑"):
            select_probes(Planner(proposal), "首字变慢", [], [{**candidate, "job": "another"}], state)
        with self.assertRaisesRegex(ValueError, "处置方向"):
            prioritize(Planner({"primary": "first_token", "support": ["O:4"], "follow_up": "prefill"}),
                       "首字变慢", hypotheses(state), state["evidence"])

    def test_model_cannot_select_cache_action_with_evidence_from_another_scope(self):
        rows = [
            observation("O:1", "prefill_p95", 80, 400),
            observation("O:2", "prefill_samples", 80, 80),
            observation("O:3", "cache_reuse", 92, 40, source="inference/dev/cluster/llm"),
        ]
        state = {"domains": ["inference"], "runbooks": [], "evidence": rows}
        proposal = {"primary": "prefill", "support": ["O:1"], "follow_up": "inference",
                    "action": "check_cache_routing"}
        with self.assertRaisesRegex(ValueError, "处置动作"):
            prioritize(Planner(proposal), "首字变慢", hypotheses(state), rows)
        rows[-1] = observation("O:3", "cache_reuse", 92, 40)
        self.assertEqual(prioritize(Planner(proposal), "首字变慢", hypotheses(state), rows).action, "check_cache_routing")

    def test_evidence_batch_fails_closed_when_scope_window_or_value_is_wrong(self):
        row = observation("O:1", "http_502", 1, 5)
        request = {"id": "O:1", "job": row["source"], "probe": "http_502"}
        window = {"end": 900, "window": 60, "baseline_end": 600}
        verify_batch([request], [row], **window)
        for key, value in (("source", "other-scope"), ("baseline_end", 601), ("current", float("nan"))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                verify_batch([request], [{**row, key: value}], **window)

    def test_recovery_preview_matches_verification_policy_and_exposes_insufficient_baseline(self):
        rate = observation("O:1", "http_502", 0.2, 8)
        count = observation("O:2", "http_samples", 8, 90)
        rule = {"id": "V:http_502", "job": rate["source"], "probe": "http_502", "sample_probe": "http_samples",
                "baseline": rate["baseline"], "incident": rate["current"], "baseline_samples": count["baseline"],
                "min_samples": 20, "min_value": None, "max_value": 0.7}
        preview, = recovery_preview([rule], [rate, count], measurements)
        checked, = span_rows([rule], [{**rate, "current": 0.5}, count], measurements)
        self.assertEqual(preview["baseline_state"], "low_samples")
        self.assertEqual(preview["sample_evidence_id"], "O:2")
        self.assertEqual(preview["upper"], checked["upper"])
        self.assertIsNone(checked["passed"])
