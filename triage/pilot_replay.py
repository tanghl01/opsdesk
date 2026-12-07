"""Replay frozen incident windows through the same planner and recovery evaluator."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Literal

from pydantic import Field, model_validator

from .agent import configured_model
from .instances import show, span
from .memory import IncidentStore
from .model_meter import ModelMeter
from .ops_catalog import INSTANCE_502, INSTANCE_METRICS, PROBES, expression
from .ops_sources import OPTIONAL
from .ops_workflow import decision_reading, investigate_ops, verify_ops
from .pilot import Config, Scope
from .session import requested_time


InstanceOutcome = Literal["ready", "empty", "denied", "timeout", "failed", "not_configured", "not_read", "incomplete"]


class ReplayInstanceReadings(Config):
    values: dict[str, list[float | None]] = Field(max_length=500)
    samples: dict[str, list[float | None]] = Field(max_length=500)
    outcomes: dict[Literal["ratio", "samples"], list[InstanceOutcome]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def three_windows(self):
        for readings, maximum in ((self.values, 100), (self.samples, None)):
            if any(not name.strip() or len(series) != 3 or any(
                    value is not None and (value < 0 or maximum is not None and value > maximum)
                    for value in series) for name, series in readings.items()):
                raise ValueError("逐实例指标和样本须提供有效的三个窗口")
        if any(len(states) != 3 for states in self.outcomes.values()):
            raise ValueError("逐实例读取状态须对应三个窗口")
        return self


class IncidentReplay(Config):
    name: str
    source: str
    question: str = Field(min_length=1, max_length=600)
    scope: Scope
    window_seconds: int = Field(ge=15, le=86400)
    baseline_end: str
    incident_end: str
    changed_at: str
    recovery_end: str
    observations: dict[str, list[float | None]]
    read_outcomes: dict[str, list[Literal["ready", "empty", "denied", "timeout", "failed", "not_configured",
                                           "not_captured"]]] = Field(default_factory=dict)
    instances_502: dict[str, list[float | None]] = Field(default_factory=dict, max_length=500)
    instance_samples_502: dict[str, list[float | None]] = Field(default_factory=dict, max_length=500)
    instance_outcomes_502: dict[Literal["ratio", "samples"], list[InstanceOutcome]] = Field(default_factory=dict)
    scrape_instances: ReplayInstanceReadings | None = None
    expected: Literal["not_recovered", "insufficient", "recovered"]
    expected_failed: list[str] = Field(default_factory=list)
    expected_pending: list[str] = Field(default_factory=list)
    omit_current: list[str] = Field(default_factory=list)
    expected_when_missing: Literal["not_recovered", "insufficient", "recovered"] | None = None

    @model_validator(mode="after")
    def valid_windows(self):
        probes = PROBES.keys() | OPTIONAL.keys()
        if any(key not in probes or len(values) != 3 for key, values in self.observations.items()):
            raise ValueError("观测值须提供每项探针的基线、故障和恢复三段")
        for key, outcomes in self.read_outcomes.items():
            if key not in probes or len(outcomes) != 3:
                raise ValueError("读取结果须对应已注册探针和三个窗口")
            if any((value is not None) != (outcome == "ready")
                   for value, outcome in zip(self.observations.get(key, [None] * 3), outcomes)):
                raise ValueError("读取结果与观测值不一致")
        if self.instances_502 and ("http_502" not in self.observations or
                                   any(not key.strip() or len(values) != 3 for key, values in self.instances_502.items())):
            raise ValueError("实例数据须提供 HTTP 502 对应的三个窗口")
        if (self.instance_samples_502 and ("http_502" not in self.observations or any(
                not key.strip() or len(values) != 3 or any(count is not None and count < 0 for count in values)
                for key, values in self.instance_samples_502.items()))) or any(
                    len(states) != 3 for states in self.instance_outcomes_502.values()):
            raise ValueError("实例样本量和读取状态须对应 HTTP 502 的三个窗口")
        keys = {rule.probe for rule in self.scope.recovery}
        if self.scrape_instances is not None and not {"scrape", "scrape_samples"} <= self.observations.keys():
            raise ValueError("逐实例抓取数据须同时提供抓取成功率和抓取样本量")
        if (set(self.expected_failed) | set(self.expected_pending)) - keys:
            raise ValueError("预期超限或缺失项须属于恢复策略")
        baseline, incident, change, end = map(requested_time, (self.baseline_end, self.incident_end, self.changed_at, self.recovery_end))
        if baseline + self.window_seconds > incident or max(incident, change) > end - self.window_seconds:
            raise ValueError("回放必须包含独立基线、故障和变更后的完整窗口")
        if bool(self.omit_current) != bool(self.expected_when_missing):
            raise ValueError("缺失变体需指定移除指标和预期结果")
        if any(key not in self.observations or self.observations[key][2] is None for key in self.omit_current):
            raise ValueError("缺失变体必须移除原复测窗中实际存在的数据")
        return self


def load_replay(path: Path):
    return IncidentReplay.model_validate_json(path.read_text(encoding="utf-8-sig"))


def replay_case(case, model=None):
    baseline, incident, change, end = map(requested_time, (case.baseline_end, case.incident_end, case.changed_at, case.recovery_end))
    window = case.window_seconds
    live = SimpleNamespace(url="replay://" + case.scope.id, job=case.scope.id, anchor=incident,
                           offset=int(incident - baseline), window=window)
    bindings = case.scope.metric_bindings()
    targets = case.scope.resolved_metric_probes()
    instance_policy = {rule.probe for rule in case.scope.recovery if rule.per_instance}

    def read(_, requests, baseline_end, current_end, *, omit=(), **options):
        if baseline_end != baseline or current_end not in (incident, end):
            raise ValueError("查询时间越出事故快照范围")
        phase = 1 if current_end == incident else 2
        records = []
        for item in requests:
            if item["job"] != case.scope.id:
                raise ValueError("查询服务越出事故快照范围")
            key = item["probe"]
            probe = PROBES.get(key)
            values = case.observations.get(key, [None] * 3)
            current = None if key in omit and phase == 2 else values[phase]
            label = probe.title if probe else key
            before = values[0] if probe and options.get("read_baseline", True) else None
            fallback = "empty" if key in case.observations else "not_captured"
            outcome = case.read_outcomes.get(key, ["ready" if value is not None else fallback for value in values])
            record = {"id": item["id"], "probe": key, "source": item["job"], "kind": "instance_ops_signal",
                            "title": label, "unit": probe.unit if probe else "条", "baseline": before, "current": current,
                            "detail": f"{span(current_end-window, current_end)} · {label} {show(values[0])} → {show(current)}",
                            "read_status": {"baseline": outcome[0] if probe and options.get("read_baseline", True) else "not_read",
                                            "current": "empty" if key in omit and phase == 2 else outcome[phase]},
                            "start": current_end-window, "end": current_end,
                            "baseline_start": baseline_end-window, "baseline_end": baseline_end}
            if probe:
                target = targets.get(key, "default")
                labels = bindings[target].labels
                query = expression(probe, case.scope.id, window, labels=labels)
                record.update(query=query, queries={"PromQL": query}, metric_target={"id": target, "labels": labels})
                if key in instance_policy:
                    record.update(replayed_instances(case, key, labels, phase, omit))
                elif key == "http_502" and phase == 1 and current is not None and case.instances_502:
                    record.update(instance_query=expression(INSTANCE_502, case.scope.id, window, labels=labels),
                                  instances=ranked_instances(case.instances_502))
            records.append(record)
        return records

    with TemporaryDirectory(prefix="triage-incident-replay-") as directory:
        store = IncidentStore(Path(directory) / "incidents.sqlite3")
        budget = case.scope.alert_investigation.max_model_calls if case.scope.alert_investigation else 5
        meter = ModelMeter(store, "replay", lambda _: None, budget) if model and budget else None
        prior = investigate_ops(model if budget else None, case.question, live, store, lambda _: None,
                                scope=case.scope, reader=read, model_meter=meter)
        live.anchor = end
        result = verify_ops("/verify", live, prior, change, store, lambda _: None, scope=case.scope, reader=read)
        failures = {row["probe"] for row in result["evidence"] if row["passed"] is False}
        pending = {row["probe"] for row in result["evidence"] if row["passed"] is None}
        observed = result["recovery_status"]
        validator = {"范围": all(row["source"] == case.scope.id for row in prior["evidence"] + result["evidence"]),
                     "时段": all(row["end"] == incident and row["baseline_end"] == baseline for row in prior["evidence"])
                     and all(row["end"] == end and row["baseline_end"] == baseline for row in result["evidence"]),
                     "证据引用": references_valid(prior) and references_valid(result),
                     "实际数值": measurements_match(case, prior, 1) and measurements_match(case, result, 2),
                     "判定": observed == case.expected and failures == set(case.expected_failed)
                     and pending == set(case.expected_pending)}
        missing = None
        if case.omit_current:
            missing = verify_ops("/verify", live, prior, change, store, lambda _: None, scope=case.scope,
                                 reader=lambda *args, **kwargs: read(*args, **kwargs, omit=case.omit_current))
            validator["指标缺失"] = missing["recovery_status"] == case.expected_when_missing
            validator["缺测证据引用与数值"] = references_valid(missing) and measurements_match(case, missing, 2, case.omit_current)
            validator["缺测范围与时段"] = all(row["source"] == case.scope.id and row["end"] == end
                                                and row["baseline_end"] == baseline for row in missing["evidence"])
        return {"name": case.name, "source": case.source, "passed": all(validator.values()), "checks": validator,
                "model": prior["planner"], "expected": case.expected, "actual": observed, "evidence": result["evidence"],
                "trace": prior["trace"], "investigation": prior, "verification": result, "missing_verification": missing,
                "model_calls": store.model_usage(["replay"])}


def ranked_instances(known):
    usable = [(key, values) for key, values in known.items() if values[0] is not None or values[1] is not None]
    return [{"instance": key, "baseline": values[0], "current": values[1]} for key, values in
            sorted(usable, key=lambda item: (-(item[1][1] or 0), item[0]))[:12]]


def replayed_instances(case, key, labels, phase, omit=()):
    if key == "http_502":
        values, samples, outcomes = case.instances_502, case.instance_samples_502, case.instance_outcomes_502
    else:
        readings = case.scrape_instances
        values, samples, outcomes = (readings.values, readings.samples, readings.outcomes) if readings else ({}, {}, {})
    metric, sample = INSTANCE_METRICS[key]
    findings = {}
    for readings, outcome, field, status, query, probe, parent in (
            (values, "ratio", "instances", "instance_read_status", "instance_query", metric, key),
            (samples, "samples", "instance_samples", "instance_sample_status", "instance_sample_query",
             sample, sample.key.removesuffix("_instance"))):
        states = outcomes.get(outcome, ("not_read",) * 3)
        removed = phase == 2 and parent in omit
        findings[field] = [{"instance": name, "baseline": series[0] if phase == 1 else None,
                            "current": None if removed else series[phase]} for name, series in sorted(readings.items())
                           if (phase == 1 and series[0] is not None) or (not removed and series[phase] is not None)]
        findings[status] = {"baseline": states[0] if phase == 1 else "not_read", "current": "empty" if removed else states[phase]}
        findings[query] = expression(probe, case.scope.id, case.window_seconds, labels=labels)
    return findings


def references_valid(report):
    by_id = {row["id"]: row for row in report["evidence"]}
    ids = by_id.keys()
    cited = set(report["citations"])
    for layer in report.get("hypotheses", ()):
        cited.update(layer["support"] + layer["counter"] + layer["context"])
        cited.update(gap["evidence"] for gap in layer["gaps"])
    plan = report.get("operator_plan") or {}
    for step in (plan.get("primary"), plan.get("follow_up")):
        if step:
            cited.update(step["evidence"] + step["context"])
    for check in plan.get("recovery_checks", ()):
        cited.update(check[key] for key in ("evidence_id", "sample_evidence_id") if check.get(key))
    for line in [report.get("conclusion", ""), *report.get("recommendations", ())]:
        cited.update(re.findall(r"\[((?:O|V):[A-Za-z0-9_]+)\]", line))
    observed = {}
    for event in report.get("trace", ()):
        basis = event.get("query_basis")
        if basis is not None:
            selected_refs = set(basis["context"] + basis["missing_samples"])
            for direction in basis["directions"]:
                selected_refs.update(direction["support"] + direction["counter"])
            readings = {row["id"]: row for row in basis["readings"]}
            if (readings.keys() != selected_refs or len(readings) != len(basis["readings"])
                    or any(observed.get(key) != reading for key, reading in readings.items())):
                return False
            cited.update(selected_refs)
        assessment = event.get("assessment")
        if assessment:
            cited.update(assessment["support"] + assessment["counter"] + assessment.get("context", []))
            cited.update(gap["evidence"] for gap in assessment.get("gaps", ()))
        if event["operation"] == "read_ops_signal":
            observed.update((row["id"], decision_reading(row)) for row in event["records"])
    return cited <= ids and len(ids) == len(report["evidence"])


def measurements_match(case, report, phase, omit=()):
    targets = case.scope.resolved_metric_probes()
    bindings = case.scope.metric_bindings()
    rules = {rule.probe: rule for rule in case.scope.recovery}
    for row in report["evidence"]:
        key = row["probe"]
        before, fault, after = case.observations.get(key, (None, None, None))
        target = targets.get(key, "default")
        if key in PROBES:
            labels = bindings[target].labels
            if (row.get("metric_target") != {"id": target, "labels": labels}
                    or row.get("query") != expression(PROBES[key], case.scope.id, case.window_seconds, labels=labels)):
                return False
        if row["baseline"] != (before if key in PROBES else None):
            return False
        if phase == 1 and row["current"] != fault:
            return False
        if key in rules and rules[key].per_instance:
            expected = replayed_instances(case, key, bindings[target].labels, phase, omit)
            if any(row.get(field) != value for field, value in expected.items()):
                return False
        elif phase == 1 and key == "http_502" and fault is not None and case.instances_502:
            if row.get("instances") != ranked_instances(case.instances_502) or row.get("instance_query") != expression(
                    INSTANCE_502, case.scope.id, case.window_seconds, labels=bindings[target].labels):
                return False
        if phase == 2 and (row["incident"] != fault or row["current"] != (None if key in omit else after)):
            return False
        if phase == 2:
            sample = rules[key].sample_probe
            base_count, _, after_count = case.observations.get(sample, (None, None, None))
            if row["baseline_samples"] != base_count or row["samples"] != (None if sample in omit else after_count):
                return False
    return True


def run_replay(path: Path, remote=False):
    model = configured_model() if remote else None
    if remote and model is None:
        raise ValueError("模型回放需要先配置公司批准的模型接口。")
    return replay_case(load_replay(path), model)
