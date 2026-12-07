import json
import unittest
from unittest.mock import Mock

import httpx
from langchain_core.messages import AIMessage
from openai import RateLimitError

from triage.pilot_model_check import check_model


class ModelContractTest(unittest.TestCase):
    def test_synthetic_probe_and_evidence_contracts(self):
        model = Mock(model_name="approved")
        model.bind_tools.return_value = model

        def answer(messages):
            case = json.loads(messages[-1].content)
            if "available" in case:
                name = "select_ops_probes"
                args = {"probes": list(case["available"])[:2], "reason": "Compare engine waiting and sample count"}
            else:
                name = "submit_ops_priorities"
                args = {"primary": "gateway", "follow_up": "inference", "support": ["E:3"]}
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "contract"}])

        model.invoke.side_effect = answer
        report = check_model(model, "approved")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["source"], "synthetic")
        self.assertEqual(report["checks"]["action_priority"]["evidence"], ["E:3"])
        self.assertEqual(model.invoke.call_count, 2)

    def test_model_mismatch_and_connection_error_do_not_trigger_more_calls(self):
        model = Mock(model_name="approved")
        self.assertEqual(check_model(model, "other")["reason"], "model_name_mismatch")
        model.bind_tools.assert_not_called()
        model.bind_tools.return_value = model
        model.invoke.side_effect = RateLimitError(
            "provider error should not be exported", response=httpx.Response(429, request=httpx.Request("POST", "https://lab.invalid")),
            body=None,
        )
        report = check_model(model, "approved")
        self.assertEqual(report["status"], "not_ready")
        self.assertEqual(report["checks"]["query_selection"]["reason"], "rate_limited")
        self.assertEqual(report["checks"]["action_priority"]["status"], "skipped")
        self.assertEqual(model.invoke.call_count, 1)
        self.assertNotIn("lab.invalid", json.dumps(report))

    def test_valid_tool_json_with_the_wrong_evidence_fails(self):
        model = Mock(model_name="approved")
        model.bind_tools.return_value = model
        model.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name": "select_ops_probes", "id": "selection",
                "args": {"probes": ["Q:1"], "reason": "Compare gateway wait with engine queue"}}]),
            AIMessage(content="", tool_calls=[{"name": "submit_ops_priorities", "id": "priorities",
                "args": {"primary": "gateway", "follow_up": "inference", "support": ["E:1"]}}]),
        ]
        report = check_model(model)
        self.assertEqual(report["status"], "not_ready")
        self.assertEqual(report["checks"]["query_selection"]["status"], "passed")
        self.assertEqual(report["checks"]["action_priority"]["reason"], "invalid_output")
