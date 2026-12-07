"""Measure admission pressure and native engine activity in matching windows."""

import json
from concurrent.futures import ThreadPoolExecutor

from langchain_core.tools import StructuredTool

from .inference_monitor import FAILURE_OUTCOMES
from .instances import key_for, number, show, span
from .prometheus import ENGINE_MEAN, ENGINE_PROBES, ENGINE_QUEUE, ENGINE_WAITING, PREFILL, PREFILL_COMPUTED, PREFILL_MEAN, QUEUE, TTFT, TTFT_COUNT, LivePrometheus, LiveSource


LABELS = {
    "arrivals": "到达请求（估计）", "ttft_count": "首字样本（估计）", "ttft_ms": "首字 P95（毫秒）", "gateway_ms": "网关排队 P95（毫秒）",
    "gateway_depth": "网关待入队峰值", "admitted": "网关在途峰值", "capacity": "网关并发上限",
    "engine_depth": "原生引擎等待峰值", "engine_percent": "引擎有积压采样（%）",
    "engine_ms": "引擎排队 P95（毫秒）", "prefill_ms": "Prefill P95（毫秒）",
    "engine_mean_ms": "引擎排队均值（毫秒）", "prefill_mean_ms": "Prefill 均值（毫秒）",
    "prefix_hit_pct": "前缀缓存 token 命中率（%）", "prefill_computed_tokens": "每请求新计算的 Prefill token",
    "failed": "服务端失败请求（估计）",
}


def pressure_for(live: LivePrometheus, source: str) -> dict:
    if source not in live.jobs:
        raise ValueError("请选择已发现的 Prometheus job。")
    job = "job=" + json.dumps(source, ensure_ascii=False)
    signals = {"ttft_ms": TTFT, "ttft_count": TTFT_COUNT, "gateway_ms": QUEUE, "prefill_ms": PREFILL, "engine_ms": ENGINE_QUEUE,
               "engine_waiting": ENGINE_WAITING, "engine_probes": ENGINE_PROBES,
               "engine_mean_ms": ENGINE_MEAN, "prefill_mean_ms": PREFILL_MEAN, "prefill_computed_tokens": PREFILL_COMPUTED}
    gauges = {"gateway_depth": "triage_inference_gateway_waiting", "admitted": "triage_inference_gateway_inflight",
              "capacity": "triage_inference_gateway_capacity", "engine_depth": "triage_inference_engine_queue_depth"}

    def expressions(offset):
        found = {key: expression for key, signal in signals.items()
                 if (expression := live.expression(signal, source, offset, group_instances=True))}
        window = f"[{live.window}s]" + (f" offset {offset}s" if offset else "")
        if live.jobs[source] in ("local", "vllm"):
            found["arrivals"] = f'sum by(instance)(increase(triage_inference_arrivals_total{{{job},request_kind="chat"}}{window}))'
        if live.jobs[source] == "vllm":
            selector = "{" + job + "}" + window
            hits = f"sum by(instance)(increase(vllm:prefix_cache_hits_total{selector}))"
            queries = f"sum by(instance)(increase(vllm:prefix_cache_queries_total{selector}))"
            found["prefix_hit_pct"] = f"100 * ({hits} / ({queries} > 0))"
        if live.jobs[source] in ("local", "vllm"):
            found["failed"] = (f'sum by(instance)(increase(triage_inference_requests_total{{{job},request_kind="chat",'
                               f'outcome=~"{FAILURE_OUTCOMES}"}}{window}))')
        if live.jobs[source] == "local":
            found.update({key: f"max by(instance)(max_over_time({metric}{{{job}}}{window}))" for key, metric in gauges.items()})
        return found

    windows = {"baseline": expressions(live.offset), "current": expressions(0)}
    flattened = {(window, key): expression for window, items in windows.items() for key, expression in items.items()}

    def query(expression):
        return {row["metric"]["instance"]: number(row["value"][1]) for row in live.query(expression)
                if row.get("metric", {}).get("instance")}

    with ThreadPoolExecutor(max_workers=6) as pool:
        values = dict(zip(flattened, pool.map(query, flattened.values())))
    names = sorted(set().union(*(set(series) for series in values.values())))
    records = []
    for instance in names:
        phases = {window: {key: values.get((window, key), {}).get(instance) for key in LABELS} for window in windows}
        for window, signals_for_window in phases.items():
            waiting = values.get((window, "engine_waiting"), {}).get(instance)
            probes = values.get((window, "engine_probes"), {}).get(instance)
            if waiting is not None and probes:
                signals_for_window["engine_percent"] = round(100 * waiting / probes, 2)
        start, end = live.anchor - live.window, live.anchor
        baseline, current = phases["baseline"], phases["current"]
        summary = "，".join(f"{label} {show(baseline[key])} → {show(current[key])}" for key, label in LABELS.items()
                           if baseline[key] is not None or current[key] is not None)
        records.append({"id": f"P:p_{key_for(instance)}", "kind": "instance_pressure", "title": f"{instance} 的入口与队列压力",
                        "instance": instance, "detail": f"{span(start, end)}。基线 → 当前。{summary}。", "windows": phases,
                        "start": start, "end": end,
                        "queries": {f"{window}.{key}": expression for (window, key), expression in flattened.items()}})
    return {"source": source, "evidence": records}


def pressure_tool(live: LivePrometheus) -> StructuredTool:
    def read_queue_pressure(source: str) -> dict:
        return pressure_for(live, source)

    return StructuredTool.from_function(read_queue_pressure, name="read_queue_pressure", args_schema=LiveSource,
                                        description="Compare arrival volume, gateway saturation, native engine backlog and prefill by instance and window. Use it to test the queueing hypothesis after timeline drilldown.")
