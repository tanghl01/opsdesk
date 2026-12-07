"""Hypothesis-driven selection of bounded, read-only investigation probes."""

import json
from dataclasses import asdict, dataclass
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from .instances import exceeds

CAUSES = {
    "traffic": "入口负载增加",
    "gateway": "网关并发槽位受限",
    "engine": "推理引擎排队增加",
    "decode": "首字后的出字变慢",
    "input_length": "输入变长",
    "prefill": "Prefill 处理变慢",
    "backend": "推理后端不可达",
    "coverage": "监控采集或样本不足影响判定",
}
REQUIRED_OBSERVATION = {
    "traffic": "两窗的入口到达请求数",
    "gateway": "两窗的网关等待，或故障窗的网关在途与容量",
    "engine": "两窗的引擎等待或积压采样",
    "decode": "两窗的首字后出字间隔",
    "input_length": "两窗的平均输入长度",
    "prefill": "两窗的 Prefill 处理耗时",
    "backend": "故障窗的后端健康探测",
    "coverage": "监控采集状态和可比样本覆盖情况",
}
MAX_INQUIRY_ROUNDS = 6


@dataclass(frozen=True)
class Observation:
    cause: str
    side: str
    source: str
    evidence: str
    detail: str


@dataclass(frozen=True)
class Probe:
    tool: str
    source: str
    tests: tuple[str, ...]
    contrast: str
    instance: str | None = None

    @property
    def key(self):
        return json.dumps([self.tool, self.source, self.instance], ensure_ascii=False)

    @property
    def args(self):
        args = {"source": self.source}
        if self.instance is not None:
            args["instance"] = self.instance
        return args


def observations_for(evidence: dict[str, dict]) -> list[Observation]:
    observations = []

    def compare(source, row, cause, label, baseline, current, *, raised=exceeds, unit=""):
        if baseline is None or current is None:
            return
        shift = raised(current, baseline)
        prefix = (row.get("instance") + " · ") if row.get("instance") else ""
        side = "support" if shift else "counter"
        observations.append(Observation(cause, side, source, row["id"],
                                        f"{prefix}{label} {baseline:g} → {current:g}{unit}，{'升高' if shift else '未见明显升高'}。"))

    for source, rows in evidence.items():
        for row in rows.values():
            kind = row["kind"]
            name = row.get("instance")
            if kind == "instance_pressure":
                baseline, current = (row["windows"][part] for part in ("baseline", "current"))
                compare(source, row, "traffic", "窗口到达请求数", baseline.get("arrivals"), current.get("arrivals"),
                        raised=lambda value, ref: value - ref >= max(3, ref * .2))
                compare(source, row, "gateway", "网关排队 P95", baseline.get("gateway_ms"), current.get("gateway_ms"), unit=" ms")
                admitted, capacity = current.get("admitted"), current.get("capacity")
                if admitted is not None and capacity:
                    observations.append(Observation("gateway", "support" if admitted >= capacity else "counter", source,
                                                    row["id"], f"{name} · 本窗网关在途峰值 {admitted:g} / 并发上限 {capacity:g}。"))
                compare(source, row, "engine", "引擎排队 P95", baseline.get("engine_ms"), current.get("engine_ms"), unit=" ms")
                compare(source, row, "engine", "引擎积压采样比例", baseline.get("engine_percent"), current.get("engine_percent"),
                        raised=lambda value, ref: value - ref > 10, unit="%")
                compare(source, row, "prefill", "Prefill P95", baseline.get("prefill_ms"), current.get("prefill_ms"), unit=" ms")
                compare(source, row, "engine", "引擎排队均值", baseline.get("engine_mean_ms"), current.get("engine_mean_ms"), unit=" ms")
                compare(source, row, "prefill", "Prefill 均值", baseline.get("prefill_mean_ms"), current.get("prefill_mean_ms"), unit=" ms")
            elif kind == "instance_timeline":
                slow = [band for band in row["bands"] if band["quality"] == "升高"]
                if slow:
                    peak = max(slow, key=lambda band: band["ttft"])
                    baseline = row["stage_baseline"]
                    compare(source, row, "gateway", "异常时段网关排队 P95", baseline.get("queue"), peak.get("queue"), unit=" ms")
                    compare(source, row, "prefill", "异常时段 Prefill P95", baseline.get("prefill"), peak.get("prefill"), unit=" ms")
                    compare(source, row, "engine", "异常时段引擎排队 P95", baseline.get("engine_queue"), peak.get("engine_queue"), unit=" ms")
                    if (peak.get("engine_probes") and baseline.get("engine_probes")
                            and peak.get("engine_waiting") is not None and baseline.get("engine_waiting") is not None):
                        compare(source, row, "engine", "异常时段引擎积压采样比例",
                                100 * baseline["engine_waiting"] / baseline["engine_probes"],
                                100 * peak["engine_waiting"] / peak["engine_probes"],
                                raised=lambda value, ref: value - ref > 10, unit="%")
            elif kind == "instance_health":
                status = row["status"]
                detail = f"{name} · {row['detail']}" if name else row["detail"]
                if status in ("metrics_missing", "scrape_down"):
                    observations.append(Observation("coverage", "support", source, row["id"], detail))
                elif status == "ready":
                    observations.append(Observation("coverage", "counter", source, row["id"], detail))
                if status in ("ready", "backend_down"):
                    observations.append(Observation("backend", "support" if status == "backend_down" else "counter",
                                                    source, row["id"], detail))
            elif kind == "instance_coverage" and row["comparable_count"] < row["instance_count"]:
                observations.append(Observation("coverage", "support", source, row["id"],
                                                f"发现 {row['instance_count']} 个实例，只有 {row['comparable_count']} 个具备同窗可比样本。"))
            elif kind == "live_metric":
                definition = {
                    "M:input_tokens": ("input_length", "平均输入 token 数", ""),
                    "M:input_chars": ("input_length", "平均输入字符数", ""),
                    "M:prefill": ("prefill", "Prefill P95", " ms"),
                    "M:queue": ("gateway", "网关排队 P95", " ms"),
                    "M:itl": ("decode", "首字后出字间隔 P95", " ms"),
                }.get(row["id"])
                if definition:
                    cause, label, unit = definition
                    compare(source, row, cause, label, row.get("baseline"), row.get("current"), unit=unit)
    return observations


def available_probes(evidence, sources, executed, tools):
    """Expose alternative checks and exclude targets and tool arguments already queried."""
    probes = []
    for source in sources:
        rows = evidence.get(source, {})
        if "I:coverage" not in rows:
            probes.append(Probe("read_instance_ttft", source, ("coverage",), "比较受影响副本与首字样本覆盖。"))
            continue
        probes.extend((
            Probe("read_instance_health", source, ("coverage", "backend"), "区分抓取失败、后端下线和实测首字异常。"),
            Probe("read_queue_pressure", source, ("traffic", "gateway", "engine", "prefill"), "对照入口到达、网关在途、原生引擎队列与 Prefill。"),
            Probe("read_prefill", source, ("prefill", "input_length"), "分别对照输入长度和 Prefill 处理时间。"),
            Probe("read_decode", source, ("decode",), "对照首字后的出字间隔，检验后续生成有没有变慢。"),
        ))
        for item in rows.values():
            if item.get("kind") == "instance_comparison" and item.get("slowdown"):
                probes.append(Probe("read_instance_window", source, ("gateway", "engine", "prefill"),
                                    "检查异常分段内各阶段是否同窗升高，避免整体均值掩盖峰值。", item["instance"]))
    return [probe for probe in probes if probe.tool in tools and probe.key not in executed]


Cause = Literal[tuple(CAUSES)]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    hypotheses: list[Cause] = Field(min_length=2, max_length=len(CAUSES))
    evidence: list[str] = Field(description="对判断有影响的证据编号，包括支持或反证")
    next_query: str


def assess(causes, facts: list[Observation]) -> list[dict]:
    records = []
    for cause in dict.fromkeys(causes):
        support = [asdict(item) for item in facts if item.cause == cause and item.side == "support"]
        counter = [asdict(item) for item in facts if item.cause == cause and item.side == "counter"]
        status = "证据混合" if support and counter else "有支持证据" if support else "有反证" if counter else "待核实"
        records.append({"cause": cause, "title": CAUSES[cause], "status": status, "supports": support, "counters": counter,
                        "missing": REQUIRED_OBSERVATION[cause] if not (support or counter) else None})
    return records


def validate_decision(raw, facts, choices, allow_stop) -> Decision:
    decision = Decision.model_validate(raw)
    causes = set(decision.hypotheses)
    if len(causes) != len(decision.hypotheses):
        raise ValueError("假设编号重复")
    if set(decision.evidence) - facts.keys():
        raise ValueError("需引用已返回的证据编号")
    unrelated = {facts[ref].cause for ref in decision.evidence} - causes
    if unrelated:
        raise ValueError("引用的证据只适用于这些假设，请保留对应假设或去掉引用：" + "、".join(sorted(unrelated)))
    if decision.next_query == "stop":
        if not allow_stop:
            raise ValueError("确认了延迟变化，仍需要至少一项能区分原因的现场查询")
    elif decision.next_query not in choices or not causes.intersection(choices[decision.next_query].tests):
        raise ValueError("所选查询未知、已执行或无法检验当前任一假设")
    return decision


def choose(model, question, facts, probes, assessment, allow_stop, scope):
    recent = facts[-30:]
    aliases = {f"f{i}": item for i, item in enumerate(recent, 1)}
    choices = {f"q{i}": probe for i, probe in enumerate(probes, 1)}
    query_ids = (*choices, "stop") if allow_stop else tuple(choices)
    fact_ids = tuple(aliases)

    class ScopedDecision(Decision):
        evidence: list[Literal[fact_ids]] if fact_ids else list[str] = Field(
            max_length=len(fact_ids), description="选出改变或支持判断的 facts 编号；没有则填空数组")
        next_query: Literal[query_ids]

    schema = StructuredTool.from_function(lambda **_: None, name="choose_investigation", args_schema=ScopedDecision,
                                          description="Submit competing hypotheses and choose one read-only discriminating probe or stop.")
    instructions = SystemMessage(
        "你是推理故障排查员。调用 choose_investigation。hypotheses 选至少两个可能原因的英文键。"
        "evidence 只填影响判断的 facts 外层 f 编号，无则填空数组。每条引用的 cause 都必须在 hypotheses 中。"
        "证据只影响其 cause，例如出字间隔只检验 decode，入口到达只检验 traffic。"
        "next_query 选出最能区分当前假设的查询键，查询必须覆盖至少一个你列出的假设。"
        "缺指标时保留待核实。允许停止且没有值得补查的指标时选 stop。"
    )
    previous = {entry["cause"]: entry["status"] for entry in assessment}
    data = HumanMessage(json.dumps({"question": question, "hypothesis_catalog": CAUSES, "previous_assessment": previous,
                                    "affected_scope": scope,
                                    "facts": {key: asdict(fact) for key, fact in aliases.items()},
                                    "queries": {key: {"name": query.tool, "args": query.args, "tests": query.tests, "contrast": query.contrast}
                                                for key, query in choices.items()}, "allow_stop": allow_stop}, ensure_ascii=False))
    correction = []
    for _ in range(2):
        reply = model.bind_tools([schema], tool_choice="required").invoke([instructions, data, *correction])
        try:
            if len(reply.tool_calls) != 1 or reply.tool_calls[0]["name"] != schema.name or reply.invalid_tool_calls:
                raise ValueError("缺少结构化调查决策")
            decision = validate_decision(reply.tool_calls[0]["args"], aliases, choices, allow_stop)
            reviewed = list(dict.fromkeys(decision.evidence))
            return decision, choices.get(decision.next_query), [{**asdict(aliases[ref]), "title": CAUSES[aliases[ref].cause]} for ref in reviewed]
        except ValueError as error:
            detail = str(error).splitlines()[0]
            correction = [HumanMessage("决策未通过核验，请重提。" + detail)]
    raise ValueError(detail)


def assessment_lines(assessment: list[dict]) -> list[str]:
    lines = []
    for item in assessment:
        lines.append(f"{item['title']} · {item['status']}")
        if item.get("missing"):
            lines.append(f"  缺少可用证据 · {item['missing']}")
        for field, label in (("supports", "支持"), ("counters", "反证")):
            points = [f"{fact['detail']} [{fact['source']}/{fact['evidence']}]" for fact in item[field]]
            lines.append(f"  {label} {' '.join(points) if points else '暂无'}")
    return lines
