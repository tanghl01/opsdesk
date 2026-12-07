"""Capture independent metric windows for a de-identified pilot replay."""

from datetime import datetime, timezone
from hashlib import sha256
from typing import Literal

from pydantic import Field, model_validator

from .ops_catalog import PROBES
from .ops_hypotheses import DIRECT, LAYER_TITLES, SAMPLE_PROBES, verify_batch
from .ops_sources import OPTIONAL, collect
from .ops_workflow import OPS_BOOKS
from .pilot import Config
from .pilot_replay import IncidentReplay
from .pilot_session import pilot_flow
from .redaction import redact

PROFILES = {
    "http": ("http_502", "http_5xx", "http_rps", "http_p95", "http_429", "probe_ok", "scrape",
             "dns_errors", "network_retrans", "deploy_gap", "logs", "traces", "changes"),
    "inference": ("ttft", "engine_p95", "engine_ready", "arrival_rps", "gateway_p95", "prefill_p95",
                  "itl_p95", "cache_reuse", "http_502", "http_rps", "logs", "traces", "changes"),
    "platform": ("probe_ok", "scrape", "cpu", "memory", "oom", "disk_free", "disk_io", "pod_restarts",
                 "pod_waiting", "pod_pending", "deploy_gap", "systemd_failed", "logs", "changes"),
    "data": ("http_5xx", "http_p95", "pg_connections", "pg_deadlocks", "pg_lag", "mysql_waits",
             "redis_hit", "redis_evicted", "kafka_lag", "rabbit_ready", "logs", "traces", "changes"),
}
CONNECTORS = {"logs": "loki", "traces": "tempo", "changes": "grafana"}
REPLAY_EPOCH = 946684800.0
EXPORT_LAYERS = {key: LAYER_TITLES[key] if key in LAYER_TITLES else OPS_BOOKS[key]["title"]
                 for key in DIRECT if key not in ("http", "first_token")}


class ReplayExport(Config):
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}$")
    question: str = Field(min_length=1, max_length=600)
    profile: Literal["http", "inference", "platform", "data"] = "http"
    extra_probes: list[str] = Field(default_factory=list, max_length=4)
    expected_layers: list[str] = Field(max_length=5)
    expected: Literal["recovered", "not_recovered", "insufficient"]
    expected_failed: list[str] = Field(default_factory=list, max_length=9)
    expected_pending: list[str] = Field(default_factory=list, max_length=9)

    @model_validator(mode="after")
    def verify(self):
        if set(self.expected_layers) - EXPORT_LAYERS.keys():
            raise ValueError("请选择可标注的故障层。证据不足时保留空列表。")
        if set(self.extra_probes) - (PROBES.keys() | OPTIONAL.keys()):
            raise ValueError("额外探针须使用已注册的名称。")
        failed, pending = set(self.expected_failed), set(self.expected_pending)
        if failed & pending or bool(failed) != (self.expected == "not_recovered") or (
                (self.expected == "insufficient" and not pending) or (self.expected == "recovered" and pending)):
            raise ValueError("标注的复测结论须与超限和待核实的必验指标一致。")
        return self


def export_probes(payload, scope):
    configured = [key for key in PROFILES[payload.profile] if key not in CONNECTORS or CONNECTORS[key] in scope.sources]
    probes = list(dict.fromkeys([*scope.required_probes(), *configured, *payload.extra_probes]))
    return list(dict.fromkeys([*probes, *(SAMPLE_PROBES[key] for key in probes if key in SAMPLE_PROBES)]))


def anonymous_scope(scope, occurrence):
    target_names = {key: f"target-{index}" for index, key in enumerate(sorted(scope.metric_targets), 1)}
    sources = {"prometheus": {"url_env": "REPLAY_PROMETHEUS", "labels": {"job": "service"}}}
    if "loki" in scope.sources:
        sources["loki"] = {"url_env": "REPLAY_LOKI", "labels": {"job": "service"}}
    if "tempo" in scope.sources:
        sources["tempo"] = {"url_env": "REPLAY_TEMPO", "labels": {"service.name": "service"}}
    if "grafana" in scope.sources:
        sources["grafana"] = {"url_env": "REPLAY_GRAFANA", "tags": ["service:service", "env:pilot"]}
    return {"id": f"sample-{occurrence[3:]}/pilot/cluster/app", "name": "试点服务", "owner_team": "pilot",
            "groups": ["pilot-replay"], "sources": sources,
            "recovery": [item.model_dump(exclude={"min_traffic_ratio"} if item.min_traffic_ratio is None else None)
                         for item in scope.recovery], "recovery_profile": scope.recovery_profile,
            "alert_investigation": {"max_model_calls": scope.alert_investigation.max_model_calls} if scope.alert_investigation else None,
            "metric_targets": {alias: {"labels": {"job": alias}} for alias in target_names.values()},
            "metric_probes": {probe: target_names.get(target, target) for probe, target in scope.metric_probes.items()}}


def anonymous_instances(fault, recovered):
    names = sorted({item["instance"] for row in (fault, recovered) for key in ("instances", "instance_samples")
                    for item in row.get(key, ())})
    aliases = {name: f"instance-{index}" for index, name in enumerate(names, 1)}
    result = {"outcomes": {}}
    for field, output, label, status in (
            ("instances", "values", "ratio", "instance_read_status"),
            ("instance_samples", "samples", "samples", "instance_sample_status")):
        previous = {item["instance"]: item for item in fault.get(field, ())}
        after = {item["instance"]: item["current"] for item in recovered.get(field, ())}
        result[output] = {aliases[name]: [previous.get(name, {}).get("baseline"), previous.get(name, {}).get("current"),
                                         after.get(name)] for name in sorted(previous.keys() | after.keys())}
        if status in fault or status in recovered:
            result["outcomes"][label] = [fault.get(status, {}).get("baseline", "not_read"),
                                         fault.get(status, {}).get("current", "not_read"),
                                         recovered.get(status, {}).get("current", "not_read")]
    return result


def anonymous_instance_evidence(fault, recovered):
    evidence = anonymous_instances(fault, recovered)
    return {"instances_502": evidence["values"], "instance_samples_502": evidence["samples"],
            "instance_outcomes_502": evidence["outcomes"]}


def capture_replay(store, identity, scope, event, investigation, verification, payload, authorize_event):
    reference = investigation.get("metric_routes")
    if not reference or reference != verification.get("metric_routes"):
        raise ValueError("原调查和复测须有相同的指标目标记录，请按当前目录重新调查并复测。")
    if (set(payload.expected_failed) | set(payload.expected_pending)) - {rule.probe for rule in scope.recovery}:
        raise ValueError("请使用服务恢复策略中的必验指标标注复测。")
    question = redact(payload.question).strip()
    if not question:
        raise ValueError("请先填写脱敏后的调查问题。")
    fault_end, after_end = investigation["anchor"], verification["anchor"]
    window, offset = investigation["window_seconds"], investigation["baseline_offset_seconds"]
    baseline_end = fault_end - offset
    if offset < window or after_end - window < max(fault_end, event["changed_at"]):
        raise ValueError("事故记录需要完整的基线、故障和处置后窗口。")
    probes = export_probes(payload, scope)
    requests = [{"id": key, "job": scope.id, "probe": key} for key in probes]
    with pilot_flow(identity, scope, store, lambda _: None, kind="试点样本导出", anchor=fault_end,
                    window=f"{window}s", offset=f"{offset}s", monitor=False, authorize_event=authorize_event,
                    expected_url=investigation["prometheus_url"], expected_routes=reference,
                    auxiliary_mode="none") as (live, step, _, options):
        rows = []
        for end, first in ((fault_end, True), (after_end, False)):
            phase = "基线与故障窗" if first else "复测窗"
            step({"role": "流程", "operation": "capture_replay", "detail": phase, "read_started": True})
            values = collect(live, requests, baseline_end, end, read_baseline=first, read_instances=True, **options)
            verify_batch(requests, values, end=end, window=window, baseline_end=baseline_end,
                         metric_routes=options["metric_routes"])
            rows.append({item["probe"]: item for item in values})
        if not options["authorize"]():
            raise PermissionError("导出权限或事件证据已变化，请重新打开事件。")

    fault, after = rows
    observations = {key: [fault[key]["baseline"], fault[key]["current"], after[key]["current"]] for key in probes}
    outcomes = {key: [fault[key]["read_status"]["baseline"], fault[key]["read_status"]["current"],
                     after[key]["read_status"]["current"]] for key in probes}
    for key in outcomes:
        if outcomes[key][0] == "not_read":
            outcomes[key][0] = "not_captured"
    occurrence = "ev-" + sha256(("opsdesk-pilot:" + event["id"]).encode()).hexdigest()[:24]

    def relative(value):
        return datetime.fromtimestamp(REPLAY_EPOCH + (value - fault_end), tz=timezone.utc).isoformat()

    replay = IncidentReplay.model_validate({
        "name": "试点事件 " + payload.case_id, "source": "team-capture:" + occurrence, "question": question,
        "scope": anonymous_scope(scope, occurrence), "window_seconds": window,
        "baseline_end": relative(baseline_end), "incident_end": relative(fault_end),
        "changed_at": relative(event["changed_at"]), "recovery_end": relative(after_end),
        "observations": observations, "read_outcomes": outcomes,
        **anonymous_instance_evidence(fault.get("http_502", {}), after.get("http_502", {})),
        **({"scrape_instances": anonymous_instances(fault["scrape"], after["scrape"])}
           if any(rule.per_instance and rule.probe == "scrape" for rule in scope.recovery) else {}),
        "expected": payload.expected, "expected_failed": payload.expected_failed, "expected_pending": payload.expected_pending,
    })
    return {"replay": replay.model_dump(mode="json", exclude={"scrape_instances"} if replay.scrape_instances is None else None),
            "filename": payload.case_id + ".json",
            "manifest": {"cases": [{"id": payload.case_id, "incident_id": occurrence, "origin": "recorded",
                                    "replay": payload.case_id + ".json", "expected_layers": payload.expected_layers}]}}
