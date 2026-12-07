"""User-triggered, read-only follow-up using a saved evidence-bound operating plan."""

import json
import re
from contextlib import closing
from math import ceil
from time import perf_counter
from typing import Literal
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field

from .instances import key_for, show, span, stamp
from .operating_plan import requires_engine_p95
from .prometheus import LivePrometheus
from .queue_pressure import LABELS, pressure_for
from .tools import NoArguments


VERIFY_COMMAND = re.compile(r"^/verify(?:\s+([0-9a-f]{32}))?$", re.I)
VERIFY_INTENT = re.compile(r"(?:已经|已完成|处理完了|已降频|已限流|已降载|已处理|已调整|改完了).{0,35}(?:验证|复测|复核|查.*恢复)|^按(?:上次|刚才|之前).{0,20}(?:验证恢复|复测)")
TOLERANCE = {"ttft_ms": 150, "gateway_ms": 20, "prefill_ms": 100, "engine_percent": 10, "engine_ms": 20,
             "engine_mean_ms": 10, "prefill_mean_ms": 15, "prefill_computed_tokens": 20}


def recovery_limit(key: str, baseline: float) -> tuple[str, float]:
    if key == "prefix_hit_pct":
        return "min", max(0, baseline - 5)
    if key == "failed":
        return "max", baseline
    factor = 1.2 if key in ("prefill_mean_ms", "prefill_computed_tokens") else 1.5
    return "max", max(baseline * factor, baseline + TOLERANCE[key])



def recovery_rows(plan: dict, measurements: dict) -> list[dict]:
    records = []
    saved_checks = plan["plan"]["checks"]
    for item in plan["evidence"].values():
        source, instance = item["source"], item["instance"]
        observed = measurements.get((source, instance), {})
        current = observed.get("windows", {}).get("current", {})
        baseline = item["windows"]["baseline"]
        incident = item["windows"]["current"]
        minimum = max(3, ceil((baseline.get("ttft_count") or 0) / 2))
        count = current.get("ttft_count")
        checks = {}
        keys = saved_checks
        if "engine_ms" not in keys and requires_engine_p95(plan["plan"].get("primary"), item):
            keys = [*keys, "engine_ms"]
        for key in keys:
            base, after = baseline.get(key), current.get(key)
            direction, limit = recovery_limit(key, base) if base is not None else (None, None)
            scored = after is not None and limit is not None
            checks[key] = {"baseline": base, "incident": incident.get(key), "after": after, "limit": limit,
                           "direction": direction, "passed": (after >= limit if direction == "min" else after <= limit) if scored else None}
        enough = count is not None and count >= minimum
        pending = [key for key, targets in plan.get("pending_checks", {}).items()
                   if any(target["source"] == source and target["instance"] == instance for target in targets)]
        missing_measurements = [key for key, check in checks.items() if check["passed"] is None]
        pending = list(dict.fromkeys([*pending, *missing_measurements]))
        violations = {key: check for key, check in checks.items() if check["passed"] is False} if enough else {}
        measured_status = "not_recovered" if violations else (
            "insufficient" if missing_measurements or not enough else "recovered"
        )
        verdict = "insufficient" if pending and measured_status == "recovered" else measured_status
        names = {"insufficient": "当前样本或指标不足，恢复待核实", "recovered": "本窗口回到原基线容差内",
                 "not_recovered": "仍异常，存在超出原基线容差的指标"}
        headline = ("已测验收指标回到基线容差内，仍有指标待核实"
                    if verdict == "insufficient" and measured_status == "recovered" else names[verdict])
        values = "，".join(f"{LABELS[key]} {show(check['baseline'])} → {show(check['incident'])} → {show(check['after'])}"
                           f"（{'下限' if check['direction'] == 'min' else '上限'} {show(check['limit'])}）" for key, check in checks.items())
        detail = f"{headline}。"
        for key, check in violations.items():
            bound = "下限" if check["direction"] == "min" else "上限"
            detail += (f"\n超限 · {LABELS[key]} 当前 {show(check['after'])}，{bound} {show(check['limit'])}"
                       f"，基线 {show(check['baseline'])}，故障窗 {show(check['incident'])}。")
        detail += f"\n基线 → 故障窗 → 当前。{values}。首字样本约 {show(count)}，最低要求 {minimum}。"
        if pending:
            detail += "待核实 · " + "、".join(LABELS[key] for key in pending) + "。"
        records.append({"id": f"V:v_{key_for(source+'/'+instance)}", "kind": "instance_recovery", "title": instance,
                        "instance": instance, "source": source, "detail": detail, "status": verdict, "measured_status": measured_status,
                        "checks": checks, "pending_checks": pending,
                        "queries": {key: value for key, value in observed.get("queries", {}).items() if key.startswith("current.")},
                        "original_reference": item["reference"], "samples": count, "minimum_samples": minimum})
    return records


Verdict = Literal["recovered", "not_recovered", "insufficient"]


class RecoveryDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str
    verdict: Verdict
    metrics: list[str]


class RecoveryAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decisions: list[RecoveryDecision]


def validate_recovery_assessment(raw: dict, targets: dict) -> list[dict]:
    submitted = RecoveryAssessment.model_validate(raw).decisions
    if len(submitted) != len(targets) or {item.target for item in submitted} != targets.keys():
        raise ValueError("需要对每个复测目标各提交一次判断")
    for decision in submitted:
        row = targets[decision.target]
        checks = row["checks"]
        metrics = set(decision.metrics)
        if metrics - checks.keys() or len(metrics) != len(decision.metrics):
            raise ValueError(f"{decision.target} 必须引用该目标已有的指标")
        if decision.verdict != row["measured_status"]:
            raise ValueError(f"{decision.target} 的判断与样本数、阈值或实测值不一致")
        if decision.verdict == "recovered" and metrics != checks.keys():
            raise ValueError(f"{decision.target} 判定恢复时需要覆盖全部验收指标")
        if decision.verdict == "not_recovered" and not any(checks[key]["passed"] is False for key in metrics):
            raise ValueError(f"{decision.target} 判定仍异常时需要引用超出容差的指标")
    return [{"source": targets[item.target]["source"], "instance": targets[item.target]["instance"],
             "evidence_id": targets[item.target]["id"], "verdict": item.verdict, "metrics": item.metrics}
            for item in submitted]


def assess_recovery(model, records: list[dict]) -> list[dict]:
    targets = {f"r{index}": row for index, row in enumerate(records, 1)}
    facts = {target: {
        "samples": row["samples"],
        "minimum_samples": row["minimum_samples"],
        "sample_coverage": "enough" if row["samples"] is not None and row["samples"] >= row["minimum_samples"] else "insufficient",
        "checks": {
            key: {**{field: check[field] for field in ("baseline", "incident", "after", "direction", "limit")},
                  "comparison": {True: "pass", False: "fail", None: "missing"}[check["passed"]]}
            for key, check in row["checks"].items()
        },
    } for target, row in targets.items()}
    metric_keys = tuple(dict.fromkeys(key for row in records for key in row["checks"]))

    class ScopedDecision(RecoveryDecision):
        target: Literal[tuple(targets)]
        metrics: list[Literal[metric_keys]]

    class ScopedAssessment(RecoveryAssessment):
        decisions: list[ScopedDecision] = Field(min_length=len(targets), max_length=len(targets))

    submit = StructuredTool.from_function(lambda decisions: None, name="submit_recovery_assessment",
                                          args_schema=ScopedAssessment,
                                          description="Assess each target from the newly observed measurements and recovery limits.")
    instructions = SystemMessage(
        "逐个目标综合逐项验收的 comparison。pass 是达到上下限，fail 是超出容差，missing 是缺数据。"
        "若 sample_coverage=enough 且所有 comparison=pass，verdict 必须是 recovered，metrics 列出该目标 checks 的全部键。"
        "若样本足够但任何一项 fail，verdict 填 not_recovered 并引用 fail 指标。其余情况填 insufficient。"
        "只判断给出的 checks，不推断其他指标。"
        "target 只填 r 开头的目标编号。调用 submit_recovery_assessment。"
    )
    inputs = HumanMessage(json.dumps(facts, ensure_ascii=False))
    retry = []
    for _ in range(2):
        reply = model.bind_tools([submit], tool_choice="required").invoke([instructions, inputs, *retry])
        try:
            calls = reply.tool_calls
            if len(calls) != 1 or calls[0]["name"] != submit.name or reply.invalid_tool_calls:
                raise ValueError("没有收到有效的结构化复测判断")
            return validate_recovery_assessment(calls[0]["args"], targets)
        except ValueError as error:
            detail = str(error).splitlines()[0]
            retry = [HumanMessage("请按窗口实测值和上下限重新提交。" + detail)]
    raise ValueError(detail)


def verify_recovery(model, question, prior, live, anchor, changed_at, store, on_step):
    operating = prior.get("operating_plan")
    if not operating or operating.get("mode") != "accepted":
        raise ValueError("此运行没有通过校验的处置计划。先请模型下钻并生成处置与恢复计划。")
    if prior.get("prometheus_url") != live.url:
        raise ValueError("打开原调查所用的 Prometheus 地址后再复测。")
    window = prior["window_seconds"]
    earliest = max(prior["anchor"], changed_at if changed_at is not None else prior["anchor"])
    if anchor - window < earliest:
        ready_at = stamp(earliest + window)
        raise ValueError(f"处理后的完整采样窗口尚未形成。{ready_at} 后可按相同的 {window} 秒窗口复测。")

    def compare_recovery() -> list[dict]:
        measurements = {}
        with closing(LivePrometheus(live.url, f"{window}s", None, anchor=anchor, allow_empty=True,
                                    allow_unavailable=True)) as current:
            sources = {item["source"] for item in operating["evidence"].values()}
            for source in sorted(sources & current.jobs.keys()):
                try:
                    evidence = pressure_for(current, source)["evidence"]
                except ValueError:
                    evidence = []
                for item in evidence:
                    measurements[(source, item["instance"])] = item
        return recovery_rows(operating, measurements)

    verify = StructuredTool.from_function(compare_recovery, name="read_recovery_window", args_schema=NoArguments,
                                          description="Read the original instances in a new matching-length Prometheus window and compare the approved metrics with the incident and saved baseline.")
    start = perf_counter()
    trace = []

    def emit(role, operation, detail, **data):
        event = {"role": role, "operation": operation, "detail": detail, "elapsed_ms": round((perf_counter()-start)*1000, 1), **data}
        trace.append(event)
        on_step(event)

    planner = "model"
    emit("流程", "phase", "模型正在读取已保存的计划与验收指标。", phase="规划复测")
    try:
        reply = model.bind_tools([verify], tool_choice="required").invoke([
            SystemMessage("用户要求复查处理后的状态。使用 read_recovery_window 读取现场证据并与已保存的基线比较。无需填写参数。"),
            HumanMessage(json.dumps({"question": question, "run": prior["id"]}, ensure_ascii=False)),
        ])
    except APIError as error:
        planner = "local_fallback"
        emit("值班台", "model_unavailable", f"模型调用失败（{type(error).__name__}），按已校验的计划继续只读复核。")
    else:
        if len(reply.tool_calls) != 1 or reply.tool_calls[0]["name"] != verify.name or reply.tool_calls[0]["args"] or reply.invalid_tool_calls:
            planner = "local_fallback"
            emit("值班台", "model_unavailable", "模型复测指令未通过校验，按原计划继续只读复核。")
        else:
            emit("模型", verify.name, "选择已保存的恢复指标并发起查询。", args={})

    emit("流程", "phase", "采集新的窗口并与故障前基线对照。", phase="恢复取证", read_started=planner == "local_fallback")
    records = verify.invoke({})
    for item in records:
        emit("取证员", verify.name, "对照故障与新采样窗口。", scope=item["source"], records=[item])
    assessment = []
    assessment_mode = "no_samples"
    if planner == "model" and any(any(check["after"] is not None for check in row["checks"].values()) for row in records):
        emit("模型", "submit_recovery_assessment", "根据新窗口数值判断已测指标是否恢复。", args={"targets": len(records)})
        try:
            assessment = assess_recovery(model, records)
        except (APIError, ValueError) as error:
            assessment_mode = "unverified"
            emit("复核员", "recovery_assessment_rejected", f"模型复测判断未通过校验（{str(error).splitlines()[0]}），使用实测结论。")
        else:
            assessment_mode = "accepted"
            labels = {"recovered": "已测指标回到基线容差内", "not_recovered": "仍有指标超出基线容差",
                      "insufficient": "已测数据不足"}
            summary = "；".join(f"{item['instance']} {labels[item['verdict']]}" for item in assessment)
            emit("复核员", "recovery_assessment_validated", "模型判断通过校验。" + summary, decisions=assessment)
    statuses = {row["status"] for row in records}
    recovery_status = next((status for status in ("not_recovered", "insufficient") if status in statuses), "recovered")
    conclusion = f"当前复测窗口 {span(anchor-window, anchor)}。\n" + "\n".join(
        f"{item['source']}/{item['instance']} · {item['detail']} [{item['id']}]" for item in records
    )
    recommendations = []
    if "not_recovered" in statuses:
        recommendations.append(operating["plan"]["if_persists"])
    if any(row["measured_status"] == "insufficient" for row in records):
        recommendations.append("在接近日常基线的流量下补齐缺少的指标和样本，再发起 /verify。")
    elif "insufficient" in statuses:
        recommendations.append("已测指标达标。补齐待核实的监控项后再确认整体恢复。")
    if planner == "local_fallback":
        conclusion = "模型调用失败，按保存的模型计划完成只读指标复核。\n" + conclusion
    emit("复核员", "verify_recovery", conclusion)
    identifier = uuid4().hex
    store.save_run(identifier, "recovery:" + prior["id"], {"status": "insufficient" if "insufficient" in statuses else "supported",
                   "summary": conclusion, "recovery_status": recovery_status, "planner": planner,
                   "model_name": model.model_name, "findings": [], "memory": [],
                   "trace": trace, "evidence": records, "citations": [item["id"] for item in records], "unverified": [],
                   "recommendations": recommendations, "tool_calls": 1, "anchor": anchor, "recovery_of": prior["id"],
                   "duration_ms": round((perf_counter()-start)*1000, 1),
                   "window_seconds": window, "prometheus_url": live.url, "changed_at": changed_at,
                   "model_assessment": {"mode": assessment_mode if planner == "model" else "model_unavailable",
                                        "decisions": assessment}})
    return {"question": question, "answer": "", "conclusion": conclusion, "id": identifier, "recommendations": recommendations,
            "recovery_of": prior["id"], "recovery_status": recovery_status, "anchor": anchor,
            "scopes": sorted({row["source"] for row in records})}
