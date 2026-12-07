import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock

from prometheus_client.parser import text_string_to_metric_families
from textual.widgets import DataTable, Input, Static

from triage.console_ui import TriageConsole
from triage.flow_progress import observe_flow
from triage.memory import IncidentStore
from triage.metrics import prometheus_payload


def sample_values(store, name):
    return [sample for family in text_string_to_metric_families(prometheus_payload(store).decode("utf-8"))
            for sample in family.samples if sample.name == name]


def recovery_record():
    return {"id": "V:v_a", "kind": "instance_recovery", "title": "replica-a", "source": "inference", "instance": "replica-a",
            "detail": "本窗口回到原基线容差内", "status": "recovered",
            "checks": {"ttft_ms": {"baseline": 150, "incident": 2000, "after": 160, "limit": 300, "passed": True}},
            "queries": {"current.ttft_ms": "actual_read_only_query"}}


class ExporterProgressTests(TestCase):
    def test_historical_runs_remain_in_the_archive_only(self):
        with TemporaryDirectory() as path:
            store = IncidentStore(Path(path) / "state.sqlite3")
            with observe_flow(store, {"h100-c06": "local"}, "复测", Mock(), monitor=False) as (_, flow):
                store.save_run("archive", "recovery:original",
                               {"status": "supported", "planner": "model", "tool_calls": 1, "evidence": [recovery_record()]})
                flow["result"] = "archive"
            self.assertIsNotNone(store.get_run("archive"))
            self.assertEqual(store.monitor_flows(None), [])
            self.assertEqual(sample_values(store, "triage_live_flow_info"), [])
            self.assertEqual(sample_values(store, "triage_live_recovery_verdict"), [])
            self.assertEqual(sample_values(store, "triage_runs_total"), [])

    def test_running_phase_and_read_tools_are_exported_before_finish(self):
        with TemporaryDirectory(prefix="triage-monitor-") as path:
            store = IncidentStore(Path(path) / "state.sqlite3")
            received = []
            with observe_flow(store, {"inference": "local"}, "调查", received.append) as (step, _):
                step({"role": "流程", "operation": "phase", "phase": "模型判断"})
                self.assertEqual(sample_values(store, "triage_live_flow_info")[0].labels["phase"], "模型判断")
                step({"role": "模型", "operation": "read_queue_pressure", "args": {"source": "inference"}})
                self.assertEqual(received[-1]["phase"], "采集证据")
                self.assertEqual(sample_values(store, "triage_live_flow_tool_calls")[0].value, 1)
                self.assertEqual(sample_values(store, "triage_live_flow_info")[0].labels["state"], "进行中")
            self.assertEqual(sample_values(store, "triage_live_flow_info")[0].labels["state"], "完成")

    def test_failed_flows_and_latest_post_change_values_are_visible(self):
        with TemporaryDirectory(prefix="triage-monitor-") as path:
            store = IncidentStore(Path(path) / "state.sqlite3")
            with self.assertRaises(RuntimeError), observe_flow(store, {"inference": "local"}, "调查", Mock()):
                raise RuntimeError("controlled interruption")
            self.assertEqual(sample_values(store, "triage_live_flow_info")[0].labels["state"], "失败")
            with observe_flow(store, {"inference": "local"}, "复测", Mock()) as (_, state):
                store.save_run("verify", "recovery:original", {"status": "supported", "planner": "model", "tool_calls": 1,
                                                                "evidence": [recovery_record()]})
                state["result"] = "verify"
            verdict = sample_values(store, "triage_live_recovery_verdict")[0]
            self.assertEqual(verdict.labels["verdict"], "恢复")
            values = {sample.labels["window"]: sample.value for sample in sample_values(store, "triage_live_recovery_value")}
            self.assertEqual(values, {"基线": 150, "故障窗": 2000, "当前": 160, "容差上限": 300})

    def test_dashboard_queries_the_same_progress_and_recovery_metric_names(self):
        path = Path(__file__).resolve().parents[1] / "observability/dashboards/triage-live.json"
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        expressions = "\n".join(target["expr"] for panel in dashboard["panels"] for target in panel["targets"])
        for name in ("triage_live_flow_info", "triage_live_recovery_value", "triage_inference_gateway_waiting"):
            self.assertIn(name, expressions)
        self.assertEqual({variable["name"] for variable in dashboard["templating"]["list"]}, {"job", "instance"})


class TerminalProgressTests(IsolatedAsyncioTestCase):
    async def test_workbench_starts_with_generic_input_and_monitoring_sources(self):
        session = Mock(model=Mock(model_name="dev-model"), label="Prometheus · 5m", inventory=Mock(return_value=[("inference", "Prometheus")]))
        app = TriageConsole(session)
        async with app.run_test(size=(142, 36)) as pilot:
            entry = app.query_one("#question", Input)
            self.assertEqual(entry.value, "")
            self.assertEqual(entry.placeholder, "描述故障现象或调查目标")
            self.assertIn("inference", app.query_one("#sources", Static).render().plain)
            self.assertEqual(app.theme, "tokyo-night")
            self.assertIn("待命", app.query_one("#state", Static).render().plain)
            await pilot.resize_terminal(82, 32)
            self.assertTrue(app.screen.has_class("compact"))
            self.assertGreater(app.query_one("#answer").size.height, 1)
            self.assertFalse(app.query_one("#right").display)
            await pilot.press("ctrl+e")
            self.assertTrue(app.screen.has_class("show-inspector"))
            self.assertGreater(app.query_one("#details").size.height, 1)
            await pilot.press("ctrl+l")
            self.assertFalse(app.query_one("#right").display)

    async def test_status_tick_after_widget_removal_is_safe(self):
        session = Mock(model=Mock(model_name="dev-model"), label="mock", inventory=Mock(return_value=[]))
        app = TriageConsole(session)
        async with app.run_test(size=(140, 40)):
            state = app.query_one("#state", Static)
            await state.remove()
            app.tick()
            self.assertFalse(list(app.query("#state")))

    async def test_terminal_updates_phase_and_post_change_metrics_during_events(self):
        session = Mock(model=Mock(model_name="dev-model"), label="mock", inventory=Mock(return_value=[]))
        app = TriageConsole(session)
        async with app.run_test(size=(140, 40)) as pilot:
            app.consume({"role": "流程", "operation": "phase", "detail": "读取恢复窗", "phase": "恢复取证"})
            app.consume({"role": "取证员", "operation": "read_recovery_window", "detail": "采样完成", "scope": "inference",
                         "records": [recovery_record()]})
            await pilot.pause()
            self.assertIn("恢复取证", app.query_one("#state", Static).render().plain)
            values = app.query_one("#metrics", DataTable).get_row_at(0)
            self.assertEqual(values[1:4], ["150", "2000", "160"])
