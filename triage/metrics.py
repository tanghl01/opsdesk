"""Prometheus collector over diagnosis results stored by the CLI and API."""

from time import time

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from .cases import METRICS
from .memory import IncidentStore
from .queue_pressure import LABELS
from .team_metrics import team_families, team_recovery_for_monitor

UNITS = {"ms": "milliseconds", "%": "percent", "token": "tokens", "/min": "per_minute"}
VERDICTS = {"recovered": "恢复", "not_recovered": "仍异常", "insufficient": "待核实"}


class TriageCollector:
    def __init__(self, store: IncidentStore):
        self.store = store

    def collect(self):
        totals, latest = self.store.dashboard_data()
        runs = CounterMetricFamily("triage_runs", "Persisted diagnosis runs.", labels=["outcome", "planner"])
        for outcome, planner, count in totals:
            runs.add_metric([outcome, planner], count)
        yield runs

        fields = {
            key: GaugeMetricFamily(f"triage_snapshot_{key}_{UNITS[unit]}",
                                   f"{label} in the latest saved snapshot.", labels=["case_id", "window"])
            for key, (label, unit, _) in METRICS.items()
        }
        duration = GaugeMetricFamily("triage_last_run_duration_seconds", "Elapsed time of the latest diagnosis.",
                                     labels=["case_id"])
        calls = GaugeMetricFamily("triage_last_run_tool_calls", "Number of tools executed in the latest diagnosis.",
                                  labels=["case_id"])
        for name, result in latest:
            if result.get("duration_ms") is not None:
                duration.add_metric([name], result["duration_ms"] / 1000)
            calls.add_metric([name], result["tool_calls"])
            for evidence in result["evidence"]:
                if evidence["kind"] == "metric":
                    key = evidence["id"].removeprefix("M:")
                    if key in fields:
                        for window in ("baseline", "current"):
                            fields[key].add_metric([name, window], evidence[window])
        yield from fields.values()
        yield duration
        yield calls
        yield from flow_families(self.store)
        yield from team_families(self.store)


def flow_families(store: IncidentStore):
    now = time()
    stage = GaugeMetricFamily("triage_live_flow_info", "Latest investigation or recovery verification stage.",
                              labels=["target_job", "kind", "phase", "state"])
    elapsed = GaugeMetricFamily("triage_live_flow_elapsed_seconds", "Elapsed time of the visible flow.", labels=["target_job", "kind"])
    calls = GaugeMetricFamily("triage_live_flow_tool_calls", "Read tools called in the visible flow.", labels=["target_job", "kind"])
    verdict = GaugeMetricFamily("triage_live_recovery_verdict", "Latest observed recovery verification result.",
                                labels=["target_job", "backend_instance", "verdict"])
    metrics = GaugeMetricFamily("triage_live_recovery_value", "Values from the last recovery evidence comparison.",
                                 labels=["target_job", "backend_instance", "metric", "window"])
    latest_checks = {}
    ops_checks = {}

    def traffic_samples(labels, title, reading):
        scrape = reading.get("probe") == "scrape"
        floor_field = "minimum_samples" if scrape else "minimum_comparable_samples"
        if reading.get(floor_field) is not None:
            sample_title = title + (" · 抓取样本" if scrape else " · 请求样本")
            for field, window in (("baseline_samples", "基线"), ("samples", "当前"), (floor_field, "验收下限")):
                if reading.get(field) is not None:
                    metrics.add_metric([*labels, sample_title, window], reading[field])

    for row in sorted(store.flow_metrics(now), key=lambda item: item["updated"]):
        pair = [row["target_job"], row["kind"]]
        stage.add_metric([*pair, row["phase"], row["state"]], 1)
        elapsed.add_metric(pair, max(0, (now if row["state"] == "进行中" else row["updated"]) - row["started"]))
        calls.add_metric(pair, row["tools"])
        result = row["result"] or {}
        for item in result.get("evidence", []):
            if item["kind"] == "instance_recovery":
                latest_checks[(item["source"], item["instance"])] = item
            elif result.get("recovery_of") and item["kind"] == "instance_ops_signal":
                latest, _ = ops_checks.setdefault(item["source"], (result["id"], {}))
                if result["id"] != latest:
                    ops_checks[item["source"]] = (result["id"], {})
                ops_checks[item["source"]][1][item["probe"]] = item
    team_scopes, team_recovery = team_recovery_for_monitor(store)
    for labels, item in latest_checks.items():
        if item["source"] in team_scopes:
            continue
        verdict.add_metric([*labels, VERDICTS[item["status"]]], 1)
        for key, observed in item["checks"].items():
            for column, label in (("baseline", "基线"), ("incident", "故障窗"), ("after", "当前"), ("limit", "容差上限")):
                if observed[column] is not None:
                    metrics.add_metric([*labels, LABELS[key], label], observed[column])
    def publish_recovery(job, status, items):
        labels = [job, "job 汇总"]
        by_instance = {}
        verdict.add_metric([*labels, VERDICTS[status]], 1)
        for item in items:
            for column, label in (("baseline", "基线"), ("incident", "故障窗"), ("current", "当前"),
                                  ("upper", "容差上限"), ("lower", "容差下限")):
                if item[column] is not None:
                    metrics.add_metric([*labels, item["title"], label], item[column])
            traffic_samples(labels, item["title"], item)
            for reading in item.get("instance_recovery", {}).get("items", ()):
                instance = [job, reading["instance"]]
                by_instance.setdefault(reading["instance"], set()).add(reading["passed"])
                for key, label in (("baseline", "基线"), ("incident", "故障窗"), ("current", "当前"),
                                   ("upper", "容差上限"), ("lower", "容差下限")):
                    if reading[key] is not None:
                        metrics.add_metric([*instance, item["title"], label], reading[key])
                traffic_samples(instance, item["title"], reading)
        for instance, statuses in by_instance.items():
            instance_status = "仍异常" if False in statuses else "待核实" if None in statuses else "恢复"
            verdict.add_metric([job, instance, instance_status], 1)

    for job, (_, items) in ops_checks.items():
        if job in team_scopes:
            continue
        passes = {item["passed"] for item in items.values()}
        status = "not_recovered" if False in passes else "insufficient" if None in passes else "recovered"
        publish_recovery(job, status, items.values())
    for job, (status, evidence) in team_recovery.items():
        publish_recovery(job, status, evidence)
    yield from (stage, elapsed, calls, verdict, metrics)


def prometheus_payload(store: IncidentStore) -> bytes:
    registry = CollectorRegistry()
    registry.register(TriageCollector(store))
    return generate_latest(registry)
