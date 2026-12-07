import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from triage.conversation import ask
from triage.inquiry import Observation, Probe, assess, observations_for, validate_decision
from triage.memory import IncidentStore
from triage.prometheus import LiveSource
from triage.queue_pressure import LABELS


class MockLive:
    url = "http://example.invalid:9098"
    anchor = 1000
    window = 45
    offset = 45
    job = "inference"
    jobs = {"inference": "local"}

    def __init__(self, sparse=False, engine_pressure=False):
        self.sparse = sparse
        self.engine_pressure = engine_pressure
        self.reads = []

    def inventory(self):
        return [{"id": self.job, "title": self.job}]

    def tools(self):
        def comparison(source):
            self.reads.append("read_instance_ttft")
            return {"source": source, "evidence": [
                {"id": "I:coverage", "kind": "instance_coverage", "title": "实例比较", "detail": "按标签对比",
                 "instance_count": 1, "comparable_count": int(not self.sparse), "primary": "replica-a" if not self.sparse else None,
                 "current_start": 955, "current_end": 1000},
                {"id": "I:i_a", "kind": "instance_comparison", "title": "replica-a", "instance": "replica-a",
                 "detail": "首字对比", "current_ttft": 700, "baseline_ttft": 130, "current_count": 2 if self.sparse else 20,
                 "baseline_count": 20, "comparable": not self.sparse, "slowdown": not self.sparse, "traffic_percent": 100},
            ]}

        def pressure(source):
            self.reads.append("read_queue_pressure")
            baseline = dict.fromkeys(LABELS)
            baseline.update(arrivals=20, ttft_ms=130, gateway_ms=1, failed=0, engine_percent=0, prefill_ms=42)
            current = {**baseline, "arrivals": 65, "ttft_ms": 700, "gateway_ms": 500, "admitted": 4, "capacity": 4, "gateway_depth": 3}
            if self.engine_pressure:
                current["engine_percent"] = 70
            return {"source": source, "evidence": [
                {"id": "P:p_a", "kind": "instance_pressure", "title": "replica-a 压力", "instance": "replica-a", "detail": "压力实测",
                 "start": 955, "end": 1000, "windows": {"baseline": baseline, "current": current}}]}

        def health(source):
            self.reads.append("read_instance_health")
            return {"source": source, "evidence": [
                {"id": "H:h_a", "kind": "instance_health", "title": "replica-a", "instance": "replica-a", "detail": "后端可达，窗口首字缺样本。",
                 "status": "metrics_missing", "scrape_up": 1, "backend_ready": 1, "failure_percent": 0, "start": 955, "end": 1000}]}

        def decode(source):
            self.reads.append("read_decode")
            return {"source": source, "evidence": [
                {"id": "M:itl", "kind": "live_metric", "title": "出字间隔", "detail": "出字间隔上升", "baseline": 30, "current": 80}]}

        return {name: StructuredTool.from_function(method, name=name, description=name, args_schema=LiveSource)
                for name, method in {"read_instance_ttft": comparison, "read_queue_pressure": pressure,
                                     "read_instance_health": health, "read_decode": decode}.items()}


class MockPlanner:
    model_name = "test-planner"

    def __init__(self, interrupt=False):
        self.interrupt = interrupt
        self.planner_inputs = []

    def bind_tools(self, tools, **options):
        name = tools[0].name

        def invoke(messages):
            data = json.loads(messages[-1].content)
            if name == "choose_investigation":
                self.planner_inputs.append(data)
                if self.interrupt and len(self.planner_inputs) > 1:
                    raise KeyboardInterrupt
                sufficient = data["affected_scope"]["inference"][0]["comparable"]
                reasons = ("traffic", "engine", "decode") if sufficient else ("backend", "coverage")
                evidence = [alias for alias, fact in data["facts"].items() if fact["cause"] in reasons]
                query = "read_queue_pressure" if sufficient else "read_instance_health"
                next_query = "stop" if data["allow_stop"] else next(alias for alias, option in data["queries"].items() if option["name"] == query)
                engine_signal = any(fact["cause"] == "engine" and fact["side"] == "support" for fact in data["facts"].values())
                if data["allow_stop"] and engine_signal:
                    next_query = next((alias for alias, option in data["queries"].items() if option["name"] == "read_decode"), "stop")
                arguments = {"hypotheses": list(reasons), "evidence": evidence, "next_query": next_query}
            elif name == "submit_report":
                arguments = data["draft"]
            elif name == "submit_mitigation":
                arguments = {"primary": "gateway", "evidence": list(data["evidence"]), "first_step": "先分批放量观察网关积压变化。",
                             "if_persists": "核对引擎槽位占用与请求长度。", "checks": ["ttft_ms", "gateway_ms", "failed"],
                             "rollback_when": "失败率继续升高时暂停并复核回退。"}
            else:
                arguments = {"source": "inference"}
            return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": "call"}])

        return type("BoundModel", (), {"invoke": staticmethod(invoke)})()


class InquiryWorkflowTests(TestCase):
    def test_model_picks_different_probes_and_revises_using_returned_evidence(self):
        for sparse, expected in ((False, "read_queue_pressure"), (True, "read_instance_health")):
            with self.subTest(sparse=sparse), TemporaryDirectory() as folder:
                live = MockLive(sparse)
                events = []
                model = MockPlanner()
                store = IncidentStore(Path(folder) / "runs.sqlite3")
                result = ask(model, "为什么首字变慢？", {}, store, events.append, live=live)
                self.assertEqual(live.reads, ["read_instance_ttft", expected])
                self.assertTrue(any(event["operation"] == "probe_reason" and expected in event["detail"] for event in events))
                self.assertIn("反证", next(event["detail"] for event in events if event["operation"] == "hypotheses_updated"))
                self.assertTrue(any(fact["evidence"].startswith("H:" if sparse else "P:") for fact in model.planner_inputs[1]["facts"].values()))
                self.assertEqual(result["hypotheses"], store.get_run(result["id"])["hypotheses"])
                if not sparse:
                    self.assertIn("停止或回退条件", " ".join(result["recommendations"]))

    def test_new_engine_evidence_leads_to_an_additional_decode_probe(self):
        with TemporaryDirectory() as folder:
            live = MockLive(engine_pressure=True)
            model, events = MockPlanner(), []
            result = ask(model, "为什么首字变慢？", {}, IncidentStore(Path(folder) / "runs.sqlite3"), events.append, live=live)
            self.assertEqual(live.reads, ["read_instance_ttft", "read_queue_pressure", "read_decode"])
            self.assertTrue(any(event["operation"] == "probe_reason" and "read_decode" in event["detail"] for event in events))
            self.assertTrue(any(fact["evidence"] == "M:itl" for hypothesis in result["hypotheses"] for fact in hypothesis["supports"]))

    def test_model_reviews_the_last_probe_even_without_another_query(self):
        with TemporaryDirectory() as folder:
            live, model, events = MockLive(engine_pressure=True), MockPlanner(), []
            original = live.tools

            def tools():
                return {name: tool for name, tool in original().items()
                        if name in {"read_instance_ttft", "read_queue_pressure"}}

            live.tools = tools
            ask(model, "为什么首字变慢？", {}, IncidentStore(Path(folder) / "runs.sqlite3"), events.append, live=live)
            stop = next(event for event in events if event["operation"] == "inquiry_stop")
            self.assertEqual(stop["selection"], "model")
            self.assertTrue(any(item["side"] == "support" for item in stop["model_review"]))
            self.assertEqual(model.planner_inputs[-1]["queries"], {})
            self.assertTrue(model.planner_inputs[-1]["allow_stop"])

    def test_resumes_fixed_window_without_repeating_completed_probe(self):
        with TemporaryDirectory() as folder:
            live, events = MockLive(), []
            store = IncidentStore(Path(folder) / "runs.sqlite3")
            with self.assertRaises(KeyboardInterrupt):
                ask(MockPlanner(interrupt=True), "为什么首字变慢？", {}, store, events.append, live=live)
            started = next(entry for entry in events if entry["operation"] == "inquiry_started")
            run_id = started["detail"].split()[1].split("，")[0]
            self.assertEqual(live.reads, ["read_instance_ttft", "read_queue_pressure"])
            self.assertIsNotNone(store.get_inquiry(run_id))
            result = ask(MockPlanner(), "为什么首字变慢？", {}, store, events.append, live=live, resume_run=run_id)
            self.assertEqual(live.reads, ["read_instance_ttft", "read_queue_pressure"])
            self.assertEqual(result["id"], run_id)
            self.assertIsNone(store.get_inquiry(run_id))

    def test_rejects_unknown_evidence_and_unrelated_query(self):
        raw = {"hypotheses": ["traffic", "engine"], "evidence": ["f1"],
               "next_query": "q1"}
        probe = Probe("read_instance_health", "inference", ("coverage", "backend"), "health")
        facts = {"f1": Observation("traffic", "counter", "inference", "P:p_a", "到达速率")}
        with self.assertRaisesRegex(ValueError, "已返回"):
            validate_decision({**raw, "evidence": ["f2"]}, facts, {"q1": probe}, False)
        with self.assertRaisesRegex(ValueError, "无法检验"):
            validate_decision(raw, facts, {"q1": probe}, False)

    def test_decode_counter_cannot_be_reassigned_to_traffic_or_engine(self):
        rows = {"M:itl": {"id": "M:itl", "kind": "live_metric", "baseline": 69.71, "current": 69.57},
                "M:input_tokens": {"id": "M:input_tokens", "kind": "live_metric", "baseline": 64, "current": 64},
                "M:prefill": {"id": "M:prefill", "kind": "live_metric", "baseline": None, "current": None}}
        facts = observations_for({"bench": rows})
        assessment = {row["cause"]: row for row in assess(("traffic", "engine", "decode", "prefill", "input_length"), facts)}
        for cause in ("traffic", "engine", "prefill"):
            self.assertEqual(assessment[cause]["status"], "待核实")
            self.assertTrue(assessment[cause]["missing"])
            self.assertEqual(assessment[cause]["counters"], [])
        self.assertEqual(assessment["decode"]["counters"][0]["evidence"], "M:itl")
        self.assertEqual(assessment["input_length"]["counters"][0]["evidence"], "M:input_tokens")

        raw = {"hypotheses": ["traffic", "engine"], "evidence": ["f1"], "next_query": "stop"}
        with self.assertRaisesRegex(ValueError, "只适用于.*decode"):
            validate_decision(raw, {"f1": facts[0]}, {}, True)

    def test_missing_engine_waiting_samples_do_not_turn_into_zero(self):
        timeline = {"kind": "instance_timeline", "id": "W:w_a",
                    "bands": [{"quality": "升高", "ttft": 700, "engine_probes": 10, "engine_waiting": None}],
                    "stage_baseline": {"engine_probes": 10, "engine_waiting": 0}}
        facts = observations_for({"bench": {"W:w_a": timeline}})
        self.assertEqual(assess(("engine",), facts)[0]["status"], "待核实")
