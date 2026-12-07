"""Let the model draft incident actions while keeping measured claims tied to evidence."""

import json
import re
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field

from .instances import exceeds
from .queue_pressure import LABELS


STAGES = {"gateway": "网关准入等待", "engine": "引擎排队", "prefill": "Prefill 处理"}
STAGE_CHECKS = {
    "gateway": ("gateway_ms",),
    "engine": ("engine_percent", "engine_mean_ms", "engine_ms"),
    "prefill": ("prefill_mean_ms", "prefill_ms"),
}
SAFETY_CHECKS = ("gateway_ms", "failed")
CACHE_CHECKS = ("prefix_hit_pct", "prefill_computed_tokens")
CACHE_ACTIONS = {
    "session_affinity_trial": "用小流量试行同一会话优先路由到原副本，保留当前路由作为对照并预留回退。",
    "cache_aware_route_trial": "用小流量试行优先路由到持有匹配前缀的副本，保留当前路由作为对照并预留回退。",
}
CHECKS = ("ttft_ms", "gateway_ms", "failed", *STAGE_CHECKS["engine"], *STAGE_CHECKS["prefill"], *CACHE_CHECKS)
METRIC_NOTATION = re.compile(r"(?i)(?<![a-z0-9])p(?:50|90|95|99)(?![a-z0-9])|[（(]\s*[%％]\s*[）)]")
UNVERIFIED_TEXT = re.compile(r"\d|[%％<>]|replica[-_]|https?://|[\x00-\x1f]|[一二三四五六七八九十百千两]+(?:毫秒|秒钟|秒内|分钟|个并发|倍)", re.I)


class ProposedPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    primary: Literal["gateway", "engine", "prefill"]
    evidence: list[str]
    first_action: Literal["session_affinity_trial", "cache_aware_route_trial"] | None = None
    first_step: str = Field(min_length=8, max_length=120)
    if_persists: str = Field(min_length=8, max_length=140)
    rollback_when: str = Field(default="失败率或受影响范围继续扩大时，停止本轮变更并复核回退条件。", max_length=140)
    checks: list[str]


def collect_plan_evidence(evidence: dict[str, dict]) -> dict[str, dict]:
    facts = {}
    for source, scoped in evidence.items():
        slow = {row["instance"] for row in scoped.values() if row["kind"] == "instance_comparison" and row["slowdown"]}
        for item in scoped.values():
            if item["kind"] != "instance_pressure" or item["instance"] not in slow:
                continue
            current, baseline = item["windows"]["current"], item["windows"]["baseline"]
            eligible = []
            if exceeds(current["gateway_ms"], baseline["gateway_ms"]) and (
                    (current["gateway_depth"] or 0) > 0 or
                    (current["capacity"] and current["admitted"] == current["capacity"]) or
                    (current["capacity"] is None and current["gateway_depth"] is None)):
                eligible.append("gateway")
            if (any(exceeds(current.get(key), baseline.get(key)) for key in ("engine_ms", "engine_mean_ms")) or (
                    current["engine_percent"] is not None and baseline["engine_percent"] is not None
                    and current["engine_percent"] > baseline["engine_percent"] + 10)):
                eligible.append("engine")
            if any(exceeds(current.get(key), baseline.get(key)) for key in STAGE_CHECKS["prefill"]):
                eligible.append("prefill")
            key = f"P{len(facts)+1}"
            facts[key] = {"source": source, "instance": item["instance"], "reference": item["id"],
                          "eligible": eligible, "start": item["start"], "end": item["end"], "windows": item["windows"]}
    return facts


def missing_windows(item: dict, key: str) -> list[str]:
    return [part for part in ("baseline", "current") if item["windows"][part].get(key) is None]


def available_checks(facts: dict[str, dict]) -> set[str]:
    return {key for key in CHECKS if all(not missing_windows(item, key) for item in facts.values())}


def requires_engine_p95(primary: str | None, item: dict) -> bool:
    return primary == "engine" or any(window.get(key) is not None for window in item["windows"].values()
                                      for key in ("engine_ms", "engine_mean_ms"))


def recovery_contract(primary: str, requested: list[str], facts: dict[str, dict]) -> tuple[list[str], dict]:
    available = available_checks(facts)
    stage = next((key for key in STAGE_CHECKS[primary] if key in available), None)
    if "ttft_ms" not in available or stage is None:
        raise ValueError("首字延迟和所选瓶颈阶段至少各需一项覆盖所有目标的可比指标")
    prefill = next((key for key in STAGE_CHECKS["prefill"] if key in available), None)
    cache_checks = [key for key in CACHE_CHECKS if primary == "prefill" or key in available]
    engine_tail = ["engine_ms"] if any(requires_engine_p95(primary, item) for item in facts.values()) else []
    relevant = ["ttft_ms", stage, *engine_tail, *SAFETY_CHECKS, *([prefill] if prefill and stage != prefill else ()),
                *cache_checks, *requested]
    relevant = list(dict.fromkeys(relevant))
    pending = {key: [{"source": item["source"], "instance": item["instance"], "missing_windows": missing_windows(item, key)}
                     for item in facts.values() if missing_windows(item, key)]
               for key in relevant if key not in available}
    return [key for key in relevant if key in available], pending


def cache_regressed(facts: dict[str, dict]) -> bool:
    if not set(CACHE_CHECKS) <= available_checks(facts):
        return False
    return all(baseline["prefix_hit_pct"] - current["prefix_hit_pct"] >= 5
               and current["prefill_computed_tokens"] > max(1.2 * baseline["prefill_computed_tokens"],
                                                             baseline["prefill_computed_tokens"] + 20)
               for baseline, current in ((item["windows"]["baseline"], item["windows"]["current"]) for item in facts.values()))


def validate_plan(raw: dict, facts: dict[str, dict]) -> ProposedPlan:
    plan = ProposedPlan.model_validate(raw)
    if not facts or set(plan.evidence) != set(facts) or len(plan.evidence) != len(facts):
        raise ValueError("处置计划需要引用每个异常副本的压力证据")
    if not all(plan.primary in item["eligible"] for item in facts.values()):
        raise ValueError("所选阶段缺少所有目标副本的相应信号")
    if not set(plan.checks) <= set(CHECKS) or len(set(plan.checks)) != len(plan.checks):
        raise ValueError("恢复指标需使用给出的编号，每项只填一次")
    recovery_contract(plan.primary, plan.checks, facts)
    cache_trial_supported = plan.primary == "prefill" and cache_regressed(facts)
    if cache_trial_supported != (plan.first_action is not None):
        raise ValueError("双窗支持缓存复用下降时请选择给出的缓存路由试验；缺证据时省略 first_action")
    if any(UNVERIFIED_TEXT.search(METRIC_NOTATION.sub("", line)) for line in (plan.first_step, plan.if_persists, plan.rollback_when)):
        raise ValueError("处置文字中出现未由证据绑定的数值、目标或操作")
    return plan


def model_plan(model, question, facts, hypotheses=None):
    available = available_checks(facts)
    phases = tuple(stage for stage in STAGES if all(stage in item["eligible"] for item in facts.values()))
    cache_actions = CACHE_ACTIONS if "prefill" in phases and cache_regressed(facts) else {}

    class ScopedPlan(ProposedPlan):
        primary: Literal[phases]
        evidence: list[Literal[tuple(facts)]]
        checks: list[Literal[tuple(sorted(available))]] if available else list[str]
        if phases == ("prefill",) and cache_actions:
            first_action: Literal[tuple(cache_actions)] = Field(description="Pick one cache trial from cache_trial_actions")
        else:
            first_action: (Literal[tuple(cache_actions)] | None) if cache_actions else None = None

    submit = StructuredTool.from_function(lambda **_: None, name="submit_mitigation", args_schema=ScopedPlan,
                                          description="Submit an incident-specific first step and recovery signals.")
    observed = ("arrivals", "gateway_depth", "admitted", "capacity", "engine_depth", *CHECKS)
    factual_view = {
        key: {"eligible": item["eligible"], "observed": {
            metric: [item["windows"][part].get(metric) for part in ("baseline", "current")]
            for metric in observed if any(item["windows"][part].get(metric) is not None for part in ("baseline", "current"))
        }} for key, item in facts.items()
    }
    instructions = SystemMessage(
        "你是推理值班工程师。调用 submit_mitigation。primary 从所有副本都有证据的阶段选，evidence 填所有证据别名。"
        "如果 primary 是 prefill 且给出了 cache_trial_actions，first_action 必须选其中一个试验，"
        "first_step 写试验前要核对哪项路由或缓存条件。其余情况 first_action 省略，first_step 写对应的可回退操作。"
        "不要把观测当成已确认的配置根因。"
        "if_persists 写效果不足后要额外检查的环节，例如缓存驱逐或流量集中。"
        "rollback_when 优先采用有数据的指标，缺证据时不要当作已观测到。"
        "动作文字不写实例名、数值、阈值、URL 或命令。checks 从 available_checks 中选改完应复测的指标编号。"
        "需要但暂时缺数的指标由后端标记待核实。"
    )
    data = HumanMessage(json.dumps({"question": question, "samples_are": "baseline,current", "evidence": factual_view,
                                    "available_checks": {key: LABELS[key] for key in CHECKS if key in available},
                                    "cache_trial_actions": cache_actions,
                                    "hypotheses": {item["cause"]: item["status"] for item in (hypotheses or [])}},
                                   ensure_ascii=False))
    retry = []
    for _ in range(2):
        reply = model.bind_tools([submit], tool_choice="required").invoke([instructions, data, *retry])
        try:
            if len(reply.tool_calls) != 1 or reply.tool_calls[0]["name"] != "submit_mitigation" or reply.invalid_tool_calls:
                raise ValueError("没有收到结构化处置计划")
            return validate_plan(reply.tool_calls[0]["args"], facts)
        except ValueError as error:
            detail = str(error).splitlines()[0]
            retry = [HumanMessage("上一份计划被拒绝。修正这一项后重新提交：" + detail)]
    raise ValueError(detail)


def operating_plan(model, question: str, evidence: dict[str, dict], hypotheses=None) -> dict | None:
    facts = collect_plan_evidence(evidence)
    if not facts or not set.intersection(*(set(row["eligible"]) for row in facts.values())):
        return None
    try:
        plan = model_plan(model, question, facts, hypotheses)
    except (APIError, ValueError) as error:
        return {"mode": "unavailable", "detail": str(error).splitlines()[0]}
    checks, pending = recovery_contract(plan.primary, plan.checks, facts)
    first = CACHE_ACTIONS.get(plan.first_action, "")
    first_note, follow_up, rollback = (line.replace(plan.first_action, "本次分流") if plan.first_action else line
                                       for line in (plan.first_step, plan.if_persists, plan.rollback_when))
    steps = [f"优先处理 {STAGES[plan.primary]}。{first}{first_note}", f"若指标仍异常，{follow_up}",
             f"停止或回退条件 · {rollback}",
             "复测 " + "、".join(LABELS[key] for key in checks) + "，按相同窗口长度和相近请求负载，分别对照正常基线和故障窗。"]
    if pending:
        steps.append("待核实 · " + "、".join(LABELS[key] for key in pending) + "。补齐对照数据后再验证。")
    return {"mode": "accepted", "plan": {**plan.model_dump(), "checks": checks}, "model_checks": plan.checks,
            "pending_checks": pending, "evidence": facts, "steps": steps}
