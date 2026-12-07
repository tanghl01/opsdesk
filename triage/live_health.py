"""Distinguish backend availability, failed requests, and telemetry coverage."""

import json
from concurrent.futures import ThreadPoolExecutor

from langchain_core.tools import StructuredTool

from .inference_monitor import FAILURE_OUTCOMES
from .instances import key_for, number, show
from .prometheus import LIVE_TTFT, VLLM_TTFT, LivePrometheus, LiveSource


def health_for(live: LivePrometheus, source: str) -> dict:
    if source not in live.jobs:
        raise ValueError("请选择已发现的 Prometheus job。")
    job = "job=" + json.dumps(source, ensure_ascii=False)
    metric = VLLM_TTFT if live.jobs[source] == "vllm" else LIVE_TTFT
    request = f'{job},request_kind="chat"'
    ttft = job if metric == VLLM_TTFT else request
    seconds = live.window
    queries = {
        "scrape_up": f"min by(instance) (up{{{job}}})",
        "backend_ready": f"min by(instance) (triage_inference_backend_ready{{{job}}})",
        "ttft_scrapes": f"max by(instance) (count_over_time({metric}_count{{{ttft}}}[{seconds}s]))",
        "failed": (f'sum by(instance) (increase(triage_inference_requests_total{{{request},'
                   f'outcome=~"{FAILURE_OUTCOMES}"}}[{seconds}s]))'),
        "completed": (f'sum by(instance) (increase(triage_inference_requests_total{{{request},'
                      f'outcome=~"success|{FAILURE_OUTCOMES}"}}[{seconds}s]))'),
    }

    def per_instance(expression):
        return {row["metric"]["instance"]: number(row["value"][1]) for row in live.query(expression)
                if row.get("metric", {}).get("instance")}

    with ThreadPoolExecutor(max_workers=5) as workers:
        values = dict(zip(queries, workers.map(per_instance, queries.values())))
    evidence = []
    for name in sorted(set().union(*(values_for_metric.keys() for values_for_metric in values.values()))):
        fields = {key: series.get(name) for key, series in values.items()}
        scraped = fields["scrape_up"]
        ready = fields["backend_ready"]
        if scraped == 0:
            status, detail = "scrape_down", "采集目标不可达，后端当前状态无法凭这组指标判断"
        elif ready == 0:
            status, detail = "backend_down", "后端探测失败"
        elif fields["ttft_scrapes"] in (0, None):
            status, detail = "metrics_missing", "窗口内缺少 TTFT 指标，无法判断首字延迟"
        elif ready == 1:
            status, detail = "ready", "后端探测正常，已收到 TTFT 指标"
        else:
            status, detail = "probe_missing", "收到 TTFT 指标，后端探测数据缺失"
        failed, completed = fields["failed"], fields["completed"]
        percent = round(100 * failed / completed, 2) if failed is not None and completed else None
        summary = f"{detail}。抓取 up={show(scraped)}，后端探测={show(ready)}，TTFT 指标采样点 {show(fields['ttft_scrapes'])}。"
        summary += (f"服务器失败率 {percent:g}%（失败约 {show(failed)} / 已完成约 {show(completed)}）"
                    if percent is not None else "服务器失败率缺少样本")
        evidence.append({**fields, "id": f"H:h_{key_for(name)}", "kind": "instance_health", "title": name,
                         "instance": name, "status": status, "failure_percent": percent, "detail": summary,
                         "start": live.anchor - seconds, "end": live.anchor, "queries": queries})
    if not evidence:
        evidence.append({"id": "H:coverage", "kind": "instance_health", "title": "采集覆盖",
                         "status": "metrics_missing", "detail": "该窗口没有副本健康或首字指标，无法判定实例是否离线。",
                         "start": live.anchor - seconds, "end": live.anchor, "queries": queries})
    return {"source": source, "evidence": evidence}


def health_tool(live: LivePrometheus) -> StructuredTool:
    def read_instance_health(source: str) -> dict:
        return health_for(live, source)

    return StructuredTool.from_function(
        read_instance_health, name="read_instance_health", args_schema=LiveSource,
        description="Compare per-instance Prometheus scrape status, backend readiness, failure rate and missing TTFT series.",
    )
