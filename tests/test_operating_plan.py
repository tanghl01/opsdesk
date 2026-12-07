from unittest import TestCase
from unittest.mock import Mock, patch

from triage.operating_plan import operating_plan, validate_plan
from triage.queue_pressure import LABELS
from triage.recovery_check import recovery_rows, validate_recovery_assessment, verify_recovery
from triage.session import TerminalSession


BASELINE = {"ttft_count": 10, "ttft_ms": 150, "gateway_ms": 1, "engine_percent": 0, "failed": 0}
INCIDENT = {"ttft_count": 38, "ttft_ms": 3100, "gateway_ms": 2600, "engine_percent": 36, "failed": 0,
            "gateway_depth": 5, "admitted": 4, "capacity": 4}
RECOVERED = {"ttft_count": 9, "ttft_ms": 170, "gateway_ms": 1.5, "engine_percent": 0, "failed": 0}
SOURCE = "inference"
RUN_ID = "12345678000012345678000012345678"


def pressure(instance, identifier, values):
    return {"id": identifier, "kind": "instance_pressure", "instance": instance, "start": 1000, "end": 1045,
            "windows": {"baseline": {key: BASELINE.get(key) for key in LABELS},
                        "current": {key: values.get(key) for key in LABELS}}, "queries": {}}


def diagnosis_evidence():
    rows = {}
    for replica, key in (("replica-a", "a"), ("replica-b", "b")):
        rows[key] = {"kind": "instance_comparison", "instance": replica, "slowdown": True}
        rows[f"P:{key}"] = pressure(replica, f"P:{key}", INCIDENT)
    return {SOURCE: rows}


def generated_plan():
    return {"primary": "gateway", "evidence": ["P1", "P2"], "first_step": "先平滑入口突发，保留日常请求作为对照。",
            "if_persists": "继续核对引擎积压和批处理槽位的占用。", "checks": ["ttft_ms", "gateway_ms", "failed", "engine_percent"]}


def mocked_model(tool, args):
    model = Mock(model_name="simulated")
    model.bind_tools.return_value.invoke.return_value = Mock(tool_calls=[{"name": tool, "args": args}], invalid_tool_calls=[])
    return model


def saved_plan():
    return operating_plan(mocked_model("submit_mitigation", generated_plan()), "具体卡在哪，先处理什么？", diagnosis_evidence())


class ModelPlanTests(TestCase):
    def test_model_writes_the_action_and_links_each_replica(self):
        plan = saved_plan()
        self.assertEqual(plan["mode"], "accepted")
        self.assertIn(generated_plan()["first_step"], plan["steps"][0])
        self.assertEqual({item["instance"] for item in plan["evidence"].values()}, {"replica-a", "replica-b"})
        self.assertNotIn("trial", plan["plan"])

    def test_metric_notation_is_allowed_without_allowing_unverified_values(self):
        facts = saved_plan()["evidence"]
        raw = {**generated_plan(), "if_persists": "核对首字 P95 和命中率（%）是否回到基线。"}
        self.assertEqual(validate_plan(raw, facts).if_persists, raw["if_persists"])
        with self.assertRaisesRegex(ValueError, "出现未由证据绑定"):
            validate_plan({**raw, "if_persists": "如果命中率低于 55% 则停止试验。"}, facts)

    def test_plan_rejects_unsupported_facts_and_unknown_checks(self):
        facts = saved_plan()["evidence"]
        cases = {"primary": "prefill", "evidence": ["P1"], "first_step": "把上限设为10个并发，再继续观察。",
                 "checks": ["ttft_ms", "gateway_ms", "failed", "invented_metric"]}
        for field, value in cases.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_plan({**generated_plan(), field: value}, facts)


def prefill_case():
    evidence = diagnosis_evidence()
    for row in evidence[SOURCE].values():
        if row["kind"] != "instance_pressure":
            continue
        row["windows"]["baseline"].update(gateway_ms=None, failed=None, prefill_mean_ms=57,
                                          prefix_hit_pct=90, prefill_computed_tokens=305)
        row["windows"]["current"].update(gateway_ms=None, failed=None, prefill_mean_ms=208,
                                         prefix_hit_pct=41, prefill_computed_tokens=1898)
    draft = {**generated_plan(), "primary": "prefill", "first_action": "session_affinity_trial",
             "first_step": "先对照原副本跨轮路由与前缀复用情况。",
             "checks": ["ttft_ms", "gateway_ms", "prefix_hit_pct"]}
    return operating_plan(mocked_model("submit_mitigation", draft), "先处理什么？", evidence)


class PrefillPlanTests(TestCase):
    def test_missing_gateway_and_failure_metrics_are_preserved_as_pending(self):
        plan = prefill_case()
        self.assertEqual(plan["mode"], "accepted")
        self.assertIn("同一会话优先路由到原副本", plan["steps"][0])
        self.assertEqual(plan["plan"]["checks"], ["ttft_ms", "prefill_mean_ms", "prefix_hit_pct", "prefill_computed_tokens"])
        self.assertEqual(set(plan["pending_checks"]), {"gateway_ms", "failed"})
        self.assertEqual(len(plan["pending_checks"]["gateway_ms"]), 2)
        self.assertIn("待核实", plan["steps"][-1])

    def test_cache_trial_requires_evidence_of_reuse_decline(self):
        accepted = prefill_case()
        raw = accepted["plan"]
        facts = accepted["evidence"]
        for item in facts.values():
            item["windows"]["current"]["prefix_hit_pct"] = None
        with self.assertRaisesRegex(ValueError, "缺证据"):
            validate_plan(raw, facts)

    def test_engine_plan_checks_available_prefill_cache_and_safety_metrics(self):
        evidence = diagnosis_evidence()
        for row in evidence[SOURCE].values():
            if row["kind"] != "instance_pressure":
                continue
            row["windows"]["baseline"].update(engine_ms=600, engine_mean_ms=80, prefill_mean_ms=48, prefix_hit_pct=96, failed=0)
            row["windows"]["current"].update(engine_ms=1050, engine_mean_ms=240, prefill_mean_ms=55, prefix_hit_pct=95, failed=8)
        draft = {**generated_plan(), "primary": "engine", "checks": ["engine_percent", "engine_mean_ms"]}
        plan = operating_plan(mocked_model("submit_mitigation", draft), "怎么复测？", evidence)
        self.assertEqual(plan["mode"], "accepted")
        self.assertEqual(set(plan["plan"]["checks"]),
                         {"ttft_ms", "engine_percent", "engine_mean_ms", "engine_ms", "gateway_ms", "failed", "prefill_mean_ms", "prefix_hit_pct"})
        self.assertEqual(plan["pending_checks"], {})
        after = {**RECOVERED, "engine_ms": 800, "engine_mean_ms": 95, "prefill_mean_ms": 48, "prefix_hit_pct": 96}
        measures = {(SOURCE, name): pressure(name, "P:after", after) for name in ("replica-a", "replica-b")}
        rows = recovery_rows(plan, measures)
        self.assertEqual({row["status"] for row in rows}, {"recovered"})

    def test_engine_plan_marks_missing_p95_pending(self):
        evidence = diagnosis_evidence()
        for row in evidence[SOURCE].values():
            if row["kind"] == "instance_pressure":
                row["windows"]["baseline"]["engine_mean_ms"] = 80
                row["windows"]["current"]["engine_mean_ms"] = 240
        draft = {**generated_plan(), "primary": "engine", "checks": ["engine_mean_ms"]}
        plan = operating_plan(mocked_model("submit_mitigation", draft), "怎么复测？", evidence)
        self.assertEqual(plan["mode"], "accepted")
        self.assertEqual(set(plan["pending_checks"]), {"engine_ms"})
        after = {**RECOVERED, "engine_mean_ms": 95}
        measures = {(SOURCE, name): pressure(name, "P:after", after) for name in ("replica-a", "replica-b")}
        for row in recovery_rows(plan, measures):
            self.assertEqual(row["status"], "insufficient")
            self.assertEqual(row["pending_checks"], ["engine_ms"])

    def test_cache_hit_rate_uses_a_minimum_and_missing_safety_checks_keep_recovery_pending(self):
        plan = prefill_case()
        recovered = {**RECOVERED, "prefill_mean_ms": 60, "prefill_computed_tokens": 310, "prefix_hit_pct": 89}
        measures = {(SOURCE, replica): pressure(replica, "P:current", recovered) for replica in ("replica-a", "replica-b")}
        records = recovery_rows(plan, measures)
        self.assertEqual({item["status"] for item in records}, {"insufficient"})
        self.assertEqual({item["measured_status"] for item in records}, {"recovered"})
        self.assertEqual(records[0]["checks"]["prefix_hit_pct"]["direction"], "min")
        self.assertTrue(records[0]["checks"]["prefix_hit_pct"]["passed"])
        measures[(SOURCE, "replica-a")]["windows"]["current"]["prefix_hit_pct"] = 41
        self.assertEqual(recovery_rows(plan, measures)[0]["status"], "not_recovered")
        missing = recovery_rows(plan, {})
        self.assertIsNone(missing[0]["checks"]["prefix_hit_pct"]["passed"])


class RecoveryTests(TestCase):
    def test_legacy_plan_rejects_recovery_when_engine_mean_passes_but_p95_fails(self):
        plan = saved_plan()
        plan["plan"]["checks"].append("engine_mean_ms")
        for item in plan["evidence"].values():
            item["windows"]["baseline"].update(engine_ms=600, engine_mean_ms=80)
            item["windows"]["current"].update(engine_ms=1050, engine_mean_ms=240)
        after = {**RECOVERED, "engine_ms": 955, "engine_mean_ms": 95}
        measures = {(SOURCE, name): pressure(name, "P:after", after) for name in ("replica-a", "replica-b")}
        row = recovery_rows(plan, measures)[0]
        self.assertEqual(row["status"], "not_recovered")
        self.assertTrue(row["checks"]["engine_mean_ms"]["passed"])
        self.assertFalse(row["checks"]["engine_ms"]["passed"])
        self.assertIn("超限 · 引擎排队 P95（毫秒） 当前 955，上限 900，基线 600，故障窗 1050。", row["detail"])
        draft = {"decisions": [{"target": "r1", "verdict": "recovered", "metrics": list(row["checks"])}]}
        with self.assertRaisesRegex(ValueError, "判断与.*不一致"):
            validate_recovery_assessment(draft, {"r1": row})
        measures[(SOURCE, "replica-a")]["windows"]["current"]["engine_ms"] = None
        row = recovery_rows(plan, measures)[0]
        self.assertEqual(row["status"], "insufficient")
        self.assertEqual(row["pending_checks"], ["engine_ms"])

    def test_comparison_distinguishes_recovery_no_load_and_high_wait(self):
        plan = saved_plan()
        for current, status in ((RECOVERED, "recovered"), ({**RECOVERED, "ttft_count": 2}, "insufficient"),
                                ({**RECOVERED, "gateway_ms": 400}, "not_recovered")):
            with self.subTest(status=status):
                measures = {(SOURCE, replica): pressure(replica, "P:current", current) for replica in ("replica-a", "replica-b")}
                self.assertEqual({item["status"] for item in recovery_rows(plan, measures)}, {status})

    def test_model_calls_the_read_only_tool_on_explicit_follow_up(self):
        model = mocked_model("read_recovery_window", {})
        keys = saved_plan()["plan"]["checks"]
        decisions = {"decisions": [{"target": target, "verdict": "recovered", "metrics": keys} for target in ("r1", "r2")]}
        model.bind_tools.return_value.invoke.side_effect = [
            model.bind_tools.return_value.invoke.return_value,
            Mock(tool_calls=[{"name": "submit_recovery_assessment", "args": decisions}], invalid_tool_calls=[]),
        ]
        store = Mock()
        current = Mock(url="http://example.invalid:9098")
        prior = {"id": RUN_ID, "anchor": 1045, "window_seconds": 45, "prometheus_url": current.url, "operating_plan": saved_plan()}
        only_recovery = {"evidence": [pressure(replica, "P:current", RECOVERED) for replica in ("replica-a", "replica-b")]}
        with patch("triage.recovery_check.LivePrometheus") as source, patch("triage.recovery_check.pressure_for", return_value=only_recovery):
            source.return_value.jobs = {SOURCE: "local"}
            result = verify_recovery(model, "/verify", prior, current, 1140, 1080, store, Mock())
        self.assertIn("本窗口回到原基线容差内", result["conclusion"])
        self.assertEqual(result["recovery_of"], RUN_ID)
        self.assertEqual([call.args[0][0].name for call in model.bind_tools.call_args_list],
                         ["read_recovery_window", "submit_recovery_assessment"])
        store.save_run.assert_called_once()
        self.assertEqual(store.save_run.call_args.args[2]["model_assessment"]["mode"], "accepted")

    def test_waits_for_a_complete_post_change_window(self):
        live = Mock(url="http://example.invalid:9098")
        prior = {"id": RUN_ID, "anchor": 1045, "window_seconds": 45, "prometheus_url": live.url, "operating_plan": saved_plan()}
        model = Mock()
        with self.assertRaisesRegex(ValueError, "完整采样窗口"):
            verify_recovery(model, "/verify", prior, live, 1110, 1080, Mock(), Mock())
        model.bind_tools.assert_not_called()

    def test_rejects_model_claim_that_latency_recovered_when_cache_is_still_low(self):
        plan = prefill_case()
        current = {**RECOVERED, "prefill_mean_ms": 60, "prefix_hit_pct": 41, "prefill_computed_tokens": 310}
        metrics = {(SOURCE, replica): pressure(replica, "P:current", current) for replica in ("replica-a", "replica-b")}
        row, *_ = recovery_rows(plan, metrics)
        targets = {"r1": row}
        draft = {"decisions": [{"target": "r1", "verdict": "recovered", "metrics": list(row["checks"])}]}
        with self.assertRaisesRegex(ValueError, "判断与.*不一致"):
            validate_recovery_assessment(draft, targets)
        draft["decisions"][0].update(verdict="not_recovered", metrics=["ttft_ms"])
        with self.assertRaisesRegex(ValueError, "超出容差"):
            validate_recovery_assessment(draft, targets)
        draft["decisions"][0]["metrics"] = ["prefix_hit_pct"]
        self.assertEqual(validate_recovery_assessment(draft, targets)[0]["verdict"], "not_recovered")

    def test_question_about_how_to_verify_does_not_trigger_recovery(self):
        store = Mock()
        session = TerminalSession(Mock(), {}, store, Mock(jobs={SOURCE: "local"}), "Prometheus")
        with patch("triage.session.ask") as diagnose, patch("triage.session.verify_recovery") as verify:
            diagnose.return_value = {"id": RUN_ID}
            verify.return_value = {"id": "new-verification"}
            session.run("两台变慢，先处理什么，处理完怎么验证恢复？", Mock(), None)
            diagnose.assert_called_once()
            verify.assert_not_called()
            session.run("我已经限流了，按刚才的方案验证恢复。", Mock(), {"id": RUN_ID})
            verify.assert_called_once()
            store.get_run.assert_called_once_with(RUN_ID)
