"""Build operational findings from live evidence and verify the model's proposed report."""

import json
from dataclasses import dataclass
from itertools import combinations

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, FiniteFloat, ValidationError

from .instances import exceeds, span


ACTIONS = {
    "gateway": "核对网关并发上限、入口请求速率和超时。队列持续积压时，先限流或分流，再观察首字 P95 和失败率是否回落。",
    "engine": "核对引擎等待队列、执行槽位和吞吐。根据可用副本的余量评估扩容或分流，复测引擎等待与首字 P95。",
    "prefill": "对比同窗的输入 token 分布、前缀命中和 Prefill GPU 负载。确认长输入占用后，评估分流长请求并复测 Prefill P95。",
    "shared": "多台副本同期退化时，先查共享网关、流量类型和资源负载。逐个验证共同因素，确认有效后再调整配置。",
    "backend": "先用独立推理探测复核。确认故障后将实例摘流，检查退出日志、显存与最近变更，恢复后用健康探测和少量请求验证再接回流量。",
    "scrape": "从 Prometheus 所在机器验证 exporter 地址、端口和采集路径，查 target 的 lastError。恢复后确认 up=1 且新指标持续出现。业务状态用独立探测确认。",
    "missing": "检查 exporter 是否输出 TTFT，核对采集路径以及指标过滤规则。待新采样进入 Prometheus 后重跑同窗诊断。",
    "measure": "补查同窗排队、Prefill、输入 token、缓存命中和上游变更，保留基线和请求量，逐项验证引起延迟变化的阶段。",
}

LABELS = {
    "gateway_queue": "网关等待升高",
    "engine_queue": "引擎队列同期积压",
    "prefill": "Prefill 耗时升高",
    "ttft": "首字延迟升高，瓶颈阶段待确认",
    "backend_down": "推理后端健康探测失败",
    "scrape_down": "Prometheus 抓取断联，业务状态待独立核对",
    "metrics_missing": "TTFT 指标缺失，首字延迟待验证",
}

METRIC_LABELS = {
    "gateway_baseline_ms": "网关排队基线 P95", "gateway_ms": "网关排队 P95",
    "engine_ms": "引擎排队 P95", "engine_waiting": "引擎有等待探测约", "prefill_ms": "Prefill P95",
    "engine_mean_ms": "引擎排队均值", "prefill_mean_ms": "Prefill 均值",
    "engine_baseline_ms": "引擎排队基线 P95", "prefill_baseline_ms": "Prefill 基线 P95",
    "engine_baseline_mean_ms": "引擎排队基线均值", "prefill_baseline_mean_ms": "Prefill 基线均值",
    "ttft_ms": "首字 P95", "ttft_baseline_ms": "首字基线 P95",
    "up": "Prometheus up", "backend_ready": "后端就绪", "ttft_scrapes": "TTFT 采样点", "failure_percent": "失败率",
}


@dataclass(frozen=True)
class Candidate:
    source: str
    issue: str
    fact: dict
    citations: list[str]
    actions: list[str]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    instance: str
    start: int
    end: int
    values: dict[str, FiniteFloat]
    actions: list[str]


class ProposedReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    findings: list[Finding]


def overlapping_slowdowns(timelines: dict[str, dict]) -> list[dict]:
    overlap = []
    for (first, left), (second, right) in combinations(timelines.items(), 2):
        for a in left["periods"]:
            for b in right["periods"]:
                start, end = max(a["start"], b["start"]), min(a["end"], b["end"])
                if start < end:
                    overlap.append({"instances": [first, second], "start": start, "end": end})
    return overlap


def diagnosis_candidates(evidence: dict[str, dict]) -> list[Candidate]:
    candidates = []

    def add(source, issue, row, start, end, values, citations, actions):
        fact = {"id": f"F{len(candidates)+1}", "instance": row["instance"], "start": int(start), "end": int(end),
                "values": {key: value for key, value in values.items() if value is not None}}
        candidates.append(Candidate(source, issue, fact, citations, actions))

    for source, rows in evidence.items():
        unhealthy = set()
        for row in rows.values():
            if row["kind"] != "instance_health" or "instance" not in row:
                continue
            action = {"backend_down": "backend", "scrape_down": "scrape", "metrics_missing": "missing"}.get(row["status"])
            if action:
                unhealthy.add(row["instance"])
                values = {"up": row["scrape_up"]}
                if row["status"] != "scrape_down":
                    values.update(backend_ready=row["backend_ready"], failure_percent=row["failure_percent"])
                add(source, row["status"], row, row["start"], row["end"], values, [row["id"]], [action])
        coverage = rows.get("I:coverage", {})
        timelines = {row["instance"]: row for row in rows.values()
                     if row["kind"] == "instance_timeline" and row["instance"] not in unhealthy}
        shared_instances = {instance for window in overlapping_slowdowns(timelines) for instance in window["instances"]}
        pressures = {row["instance"]: row for row in rows.values() if row["kind"] == "instance_pressure"}
        for row in rows.values():
            if row["kind"] != "instance_comparison" or not row["slowdown"] or row["instance"] in unhealthy:
                continue
            start, end = coverage["current_start"], coverage["current_end"]
            values = {"ttft_baseline_ms": row["baseline_ttft"], "ttft_ms": row["current_ttft"]}
            issue, actions, citations = "ttft", ["measure"], [row["id"]]
            timeline = timelines.get(row["instance"])
            bands = [band for band in timeline["bands"] if band["quality"] == "升高"] if timeline else []
            if bands:
                band = max(bands, key=lambda sample: sample["ttft"])
                baseline = timeline["stage_baseline"]
                start, end = band["start"], band["end"]
                values["ttft_ms"] = band["ttft"]
                citations.append(timeline["id"])
                if exceeds(band["queue"], baseline.get("queue")):
                    issue, actions = "gateway_queue", ["gateway"]
                    values.update(gateway_baseline_ms=baseline["queue"], gateway_ms=band["queue"])
                native_wait = exceeds(band.get("engine_queue"), baseline.get("engine_queue"))
                probes = band.get("engine_probes") or 0
                baseline_probes = baseline.get("engine_probes") or 0
                engine_busy = bool(probes and baseline_probes and
                                   (band.get("engine_waiting") or 0) / probes > (baseline.get("engine_waiting") or 0) / baseline_probes + .1)
                if native_wait or engine_busy:
                    if issue == "ttft":
                        issue, actions = "engine_queue", []
                    actions.append("engine")
                    values.update(engine_ms=band.get("engine_queue"), engine_waiting=band.get("engine_waiting"))
                if exceeds(band["prefill"], baseline.get("prefill")):
                    if issue == "ttft":
                        issue, actions = "prefill", []
                    actions.append("prefill")
                    values["prefill_ms"] = band["prefill"]
            elif (pressure := pressures.get(row["instance"])) and pressure["start"] == start and pressure["end"] == end:
                baseline, current = (pressure["windows"][window] for window in ("baseline", "current"))
                stages = [
                    ("gateway_queue", "gateway", "gateway_ms", "gateway_baseline_ms"),
                    ("engine_queue", "engine", "engine_ms", "engine_baseline_ms"),
                    ("engine_queue", "engine", "engine_mean_ms", "engine_baseline_mean_ms"),
                    ("prefill", "prefill", "prefill_ms", "prefill_baseline_ms"),
                    ("prefill", "prefill", "prefill_mean_ms", "prefill_baseline_mean_ms"),
                ]
                for stage, action, metric, baseline_metric in stages:
                    if exceeds(current.get(metric), baseline.get(metric)):
                        if issue == "ttft":
                            issue, actions = stage, []
                            citations.append(pressure["id"])
                        if action not in actions:
                            actions.append(action)
                        values.update({baseline_metric: baseline[metric], metric: current[metric]})
            if row["instance"] in shared_instances:
                actions.insert(0, "shared")
            add(source, issue, row, start, end, values, citations, actions)
    return candidates


def evidence_plan(candidates: list[Candidate]) -> list[dict]:
    return [{**item.fact, "actions": item.actions} for item in candidates]


def validate_report(raw: str, candidates: list[Candidate]) -> list[dict]:
    try:
        report = ProposedReport.model_validate_json(raw)
    except ValidationError as error:
        fields = [".".join(map(str, item["loc"])) or "JSON" for item in error.errors(include_input=False)]
        raise ValueError("结构化报告的字段不符合要求 " + "、".join(fields)) from error
    expected = {item.fact["id"]: item for item in candidates}
    if sorted(finding.id for finding in report.findings) != sorted(expected):
        raise ValueError("定位项缺失、重复或编号未知")
    for finding in report.findings:
        reference = expected[finding.id]
        for field in ("instance", "start", "end", "values"):
            if getattr(finding, field) != reference.fact[field]:
                raise ValueError(f"{finding.id} 的 {field} 与证据不符")
        if not finding.actions or len(set(finding.actions)) != len(finding.actions) or not set(finding.actions) <= set(reference.actions):
            raise ValueError(f"{finding.id} 的处置动作缺少关联证据或重复")
    return [finding.model_dump() for finding in report.findings]


def propose_report(model, question: str, candidates: list[Candidate]) -> str:
    actions = {code: ACTIONS[code] for item in candidates for code in item.actions}
    submit = StructuredTool.from_function(lambda findings: None, name="submit_report", args_schema=ProposedReport,
                                          description="Submit the validated incident findings and their action order.")
    reply = model.bind_tools([submit], tool_choice="required").invoke([
        SystemMessage("你是推理值班排障员。调用 submit_report。复制 draft.findings 中每项的 id、instance、start、end、values，"
                      "所有定位项均须保留。结合症状排列处置顺序，可以把每项的 actions 按优先级重排或选其中一部分。禁止新增编号、数值、"
                      "时间、动作或其他字段。多台一起变慢时保留 shared 动作。"),
        HumanMessage(json.dumps({"question": question, "draft": {"findings": evidence_plan(candidates)}, "action_options": actions}, ensure_ascii=False)),
    ])
    if len(reply.tool_calls) != 1 or reply.tool_calls[0]["name"] != "submit_report" or reply.invalid_tool_calls:
        raise ValueError("模型未提交有效的结构化报告")
    return json.dumps(reply.tool_calls[0]["args"], ensure_ascii=False)


def render_diagnosis(candidates: list[Candidate], plan: list[dict]) -> tuple[list[dict], list[str]]:
    expected = {item.fact["id"]: item for item in candidates}
    findings = []
    action_targets: dict[str, list[str]] = {}
    for item in plan:
        reference = expected[item["id"]]
        facts = reference.fact
        metrics = []
        for key, value in facts["values"].items():
            unit = " ms" if key.endswith("_ms") else "%" if key == "failure_percent" else " 次" if key == "engine_waiting" else ""
            metrics.append(f"{METRIC_LABELS[key]} {value:g}{unit}")
        location = f"{reference.source}/{facts['instance']} · {LABELS[reference.issue]}"
        detail = f"{span(facts['start'], facts['end'])}。{'，'.join(metrics)}。" if metrics else span(facts['start'], facts['end'])
        findings.append({**facts, "issue": reference.issue, "title": location, "detail": detail,
                         "citations": reference.citations, "actions": item["actions"]})
        actions = list(item["actions"])
        if "shared" in reference.actions and "shared" not in actions:
            actions.insert(0, "shared")
        for code in actions:
            action_targets.setdefault(code, []).append(f"{reference.source}/{facts['instance']}")
    recommendations = [f"{'、'.join(dict.fromkeys(targets))} · {ACTIONS[code]}" for code, targets in action_targets.items()]
    return findings, recommendations
