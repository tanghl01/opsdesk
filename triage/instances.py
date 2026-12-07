"""Per-instance comparisons and evidence windows for live TTFT investigations."""

import hashlib
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from langchain_core.tools import StructuredTool
from pydantic import Field

from .prometheus import ENGINE_PROBES, ENGINE_QUEUE, ENGINE_WAITING, PREFILL, QUEUE, TTFT, TTFT_COUNT, LivePrometheus, LiveSource

MIN_SAMPLES = 3
MAX_INSTANCES_SHOWN = 8


class InstanceArgument(LiveSource):
    instance: str = Field(min_length=1, max_length=180, description="Exact instance value from read_instance_ttft.")


def number(value) -> float | None:
    amount = float(value)
    return round(amount, 2) if math.isfinite(amount) else None


def stamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).astimezone().isoformat(sep=" ", timespec="seconds")


def span(start: float, end: float) -> str:
    return f"{stamp(start)} 至 {stamp(end)}"


def show(value: float | None) -> str:
    return "缺数据" if value is None else f"{value:g}"


def milliseconds(value: float | None) -> str:
    return "缺数据" if value is None else f"{value:g} ms"


def exceeds(current: float | None, baseline: float | None) -> bool:
    return current is not None and baseline is not None and current - baseline > max(20, baseline * 0.2)


def key_for(instance: str) -> str:
    return hashlib.sha256(instance.encode()).hexdigest()[:12]


def instances_for(live: LivePrometheus, source: str) -> dict:
    if source not in live.jobs:
        raise ValueError("请选择已发现的 Prometheus job。")
    expressions = {
        "current_ttft": live.expression(TTFT, source, 0, group_instances=True),
        "baseline_ttft": live.expression(TTFT, source, live.offset, group_instances=True),
        "current_count": live.expression(TTFT_COUNT, source, 0, group_instances=True),
        "baseline_count": live.expression(TTFT_COUNT, source, live.offset, group_instances=True),
    }

    def series(expr: str) -> dict[str, float | None]:
        if expr is None:
            return {}
        return {row["metric"]["instance"]: number(row["value"][1]) for row in live.query(expr)
                if row.get("metric", {}).get("instance")}

    with ThreadPoolExecutor(max_workers=4) as workers:
        values = dict(zip(expressions, workers.map(series, expressions.values())))
    names = sorted(set().union(*(set(rows) for rows in values.values())))
    total = sum(value or 0 for value in values["current_count"].values())
    ranked = []
    for name in names:
        item = {field: mapping.get(name) for field, mapping in values.items()}
        current, baseline = item["current_ttft"], item["baseline_ttft"]
        comparable = current is not None and baseline is not None and min(
            item["current_count"] or 0, item["baseline_count"] or 0
        ) >= MIN_SAMPLES
        slowdown = comparable and exceeds(current, baseline)
        share = round(100 * (item["current_count"] or 0) / total, 1) if total else None
        increase = round(current - baseline, 2) if comparable else None
        status = "明显上升" if slowdown else "未见明显上升" if comparable else "样本不足"
        ranked.append({**item, "id": f"I:i_{key_for(name)}", "kind": "instance_comparison", "title": name,
                       "instance": name, "instance_status": status, "increase_ms": increase,
                       "traffic_percent": share, "comparable": comparable, "slowdown": slowdown,
                       "detail": f"P95 {show(baseline)} → {show(current)} ms；样本约 "
                                 f"{show(item['baseline_count'])} → {show(item['current_count'])}；"
                                 f"当前流量占比 {show(share)}%；{status}。"})
    ranked.sort(key=lambda item: (not item["slowdown"], not item["comparable"],
                                   -(item["increase_ms"] or 0) * (item["traffic_percent"] or 0), item["instance"]))
    comparable_count = sum(item["comparable"] for item in ranked)
    slow_count = sum(item["slowdown"] for item in ranked)
    primary = ranked[0]["instance"] if slow_count else None
    hint = f"优先下钻 {primary}。" if primary else ""
    if slow_count > 1:
        hint = f"优先下钻 {primary}，同步核对其他变慢副本。"
    if len(names) == 1:
        hint += "当前只有一个抓取实例，无法对比副本。"
    elif not comparable_count:
        hint += "没有实例具备足够的两窗口样本。"
    coverage = {
        "id": "I:coverage", "kind": "instance_coverage", "title": "实例比较",
        "instance_count": len(names), "comparable_count": comparable_count, "slow_count": slow_count,
        "primary": primary, "suggested_instance": primary or (ranked[0]["instance"] if len(names) == 1 else None),
        "current_start": live.anchor - live.window, "current_end": live.anchor,
        "baseline_start": live.anchor - live.offset - live.window, "baseline_end": live.anchor - live.offset,
        "queries": {key: value for key, value in expressions.items() if value},
        "detail": f"发现 {len(names)} 个抓取实例，{comparable_count} 个可比较，{slow_count} 个明显升高。{hint}",
    }
    shown = ranked[:MAX_INSTANCES_SHOWN]
    if len(shown) < len(ranked):
        coverage["detail"] += f" 显示前 {len(shown)} 个。"
    return {"source": source, "evidence": [coverage, *shown]}


def timeline_for(live: LivePrometheus, source: str, instance: str, comparison: dict) -> dict:
    row = next((row for row in comparison["evidence"] if row.get("instance") == instance), None)
    if row is None:
        choices = [row["instance"] for row in comparison["evidence"] if "instance" in row]
        raise ValueError("实例需要来自本轮实例比较，当前可选：" + "、".join(choices))
    tick_count = min(6, max(1, live.window // 15))
    width = live.window // tick_count
    end = math.floor(live.anchor)
    start = end - (tick_count - 1) * width
    phases = (QUEUE, ENGINE_QUEUE, ENGINE_WAITING, ENGINE_PROBES, PREFILL)
    signals = (TTFT, TTFT_COUNT, *phases)
    queries = {signal.key: expression for signal in signals
               if (expression := live.expression(signal, source, 0, instance=instance, seconds=width))}

    def timeline(expr: str) -> dict[int, float | None]:
        series = live.query_range(expr, start, end, width)
        return {round(point[0]): number(point[1]) for entry in series for point in entry["values"]}

    stage_queries = {signal.key: expression for signal in phases
                     if (expression := live.expression(signal, source, live.offset, instance=instance))}
    with ThreadPoolExecutor(max_workers=4) as workers:
        values = dict(zip(queries, workers.map(timeline, queries.values())))
        stage_baseline = dict(zip(stage_queries, workers.map(live.value, stage_queries.values())))
    bands = []
    periods = []
    baseline = row["baseline_ttft"] if row["comparable"] else None
    for timestamp in range(start, end + 1, width):
        sample = {signal.key: values.get(signal.key, {}).get(timestamp) for signal in signals}
        valid_count = (sample["ttft_count"] or 0) >= MIN_SAMPLES
        rising = valid_count and exceeds(sample["ttft"], baseline)
        quality = ("样本不足" if not valid_count else "缺基线" if baseline is None else
                   "指标缺失" if sample["ttft"] is None else "升高" if rising else "未见明显升高")
        band = {"start": timestamp - width, "end": timestamp, "quality": quality, **sample}
        bands.append(band)
        if rising:
            if periods and periods[-1]["end"] == band["start"]:
                periods[-1]["end"] = band["end"]
                periods[-1]["peak"] = max(periods[-1]["peak"], band["ttft"])
            else:
                periods.append({"start": band["start"], "end": band["end"], "peak": band["ttft"]})
    detail = "；".join(f"{span(item['start'], item['end'])}，分段 P95 峰值 {item['peak']:g} ms" for item in periods)
    if not detail:
        detail = "当前窗口未识别出样本充分且高于该实例基线的时间段。"
    window = {"id": f"W:w_{key_for(instance)}", "title": f"{instance} 的异常时间段",
              "kind": "instance_timeline", "instance": instance, "detail": detail, "periods": periods, "bands": bands,
              "baseline": baseline, "stage_baseline": stage_baseline, "stage_baseline_queries": stage_queries,
              "queries": queries, "step_seconds": width, "evaluation_start": start, "evaluation_end": end}
    return {"source": source, "evidence": [window]}


def evidence_lines(item: dict, *, with_queries: bool = False) -> list[str]:
    lines = [item["detail"]]
    context = item.get("diagnostic_context")
    if context and context["first_at"] is not None:
        lines.append(f"样本时间 {span(context['first_at'], context['last_at'])}")
        if context["slowest_trace"]:
            lines.append(f"最长错误链路开始于 {stamp(context['slowest_trace']['at'])}。")
    if item["kind"] == "instance_health":
        lines.append(span(item["start"], item["end"]))
    if item["kind"] == "instance_coverage":
        lines.extend([f"当前  {span(item['current_start'], item['current_end'])}",
                      f"基线  {span(item['baseline_start'], item['baseline_end'])}"])
    if item["kind"] == "instance_timeline":
        phases = item["stage_baseline"]
        lines.append(f"实例基线：TTFT {milliseconds(item['baseline'])} · {phase_line(phases)}")
        for band in item["bands"]:
            lines.append(f"{span(band['start'], band['end'])} · {band['quality']}\n"
                         f"  TTFT {milliseconds(band['ttft'])} · {phase_line(band)} · 样本约 {show(band['ttft_count'])}")
    if with_queries and "queries" in item:
        lines.extend(f"PromQL {field}: {expr}" for field, expr in item["queries"].items())
        if item["kind"] == "instance_timeline":
            lines.append(f"query_range 评估点：{span(item['evaluation_start'], item['evaluation_end'])}，"
                         f"步长 {item['step_seconds']} 秒")
            lines.extend(f"基线 PromQL {field}: {expr}" for field, expr in item["stage_baseline_queries"].items())
    return lines


def phase_line(fields: dict) -> str:
    engine = fields.get("engine_queue")
    probes = fields.get("engine_probes")
    if engine is not None:
        engine_detail = f"引擎排队 {milliseconds(engine)}"
    elif probes:
        engine_detail = f"引擎有等待约 {show(fields.get('engine_waiting'))} / {show(probes)} 次探测"
    else:
        engine_detail = "引擎排队缺数据"
    return f"网关排队 {milliseconds(fields.get('queue'))} · {engine_detail} · Prefill {milliseconds(fields.get('prefill'))}"


def summarize_instances(evidence: dict[str, dict]) -> list[str]:
    result = []
    for source, fields in evidence.items():
        for row in fields.values():
            if row["kind"] == "instance_health":
                result.append(f"{row['title']} · {row['detail']} [{row['id']}]")
        coverage = fields.get("I:coverage")
        if not coverage:
            continue
        primary = coverage["primary"]
        comparison = next((item for item in fields.values() if item.get("instance") == primary
                           and item["kind"] == "instance_comparison"), None)
        summary = f"{source}：{coverage['detail']}"
        if comparison:
            summary += (f" {primary} 的首字 P95 从 {show(comparison['baseline_ttft'])} 升至 "
                        f"{show(comparison['current_ttft'])} ms，约占当前请求的 {show(comparison['traffic_percent'])}%。"
                        f" [{comparison['id']}]")
        result.append(summary)
        for item in fields.values():
            if item["kind"] == "instance_timeline":
                result.append(f"{item['instance']}：{item['detail']} [{item['id']}]")
    return result


def instance_tools(live: LivePrometheus) -> dict[str, StructuredTool]:
    cached: dict[tuple[float, str], dict] = {}

    def read_instance_ttft(source: str) -> dict:
        key = (live.anchor, source)
        if key not in cached:
            cached[key] = instances_for(live, source)
        return cached[key]

    def read_instance_window(source: str, instance: str) -> dict:
        return timeline_for(live, source, instance, read_instance_ttft(source))

    return {
        "read_instance_ttft": StructuredTool.from_function(
            read_instance_ttft, name="read_instance_ttft", args_schema=LiveSource,
            description="Compare current and baseline TTFT P95, sample counts and traffic share for each inference instance.",
        ),
        "read_instance_window": StructuredTool.from_function(
            read_instance_window, name="read_instance_window", args_schema=InstanceArgument,
            description="For one exact observed instance, find slow time bands and query TTFT, queue and prefill during each band.",
        ),
    }
