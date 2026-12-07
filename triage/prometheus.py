"""Read-only Prometheus tools for time-aligned inference investigations."""

import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from langchain_core.tools import StructuredTool
from pydantic import Field

from .tools import NoArguments

DEFAULT_URL = "http://127.0.0.1:9098"
LIVE_TTFT = "triage_inference_ttft_seconds"
VLLM_TTFT = "vllm:time_to_first_token_seconds"


@dataclass(frozen=True)
class Signal:
    key: str
    label: str
    unit: str
    local: str | None
    vllm: str | None
    method: str = "p95"
    factor: int = 1000


TTFT = Signal("ttft", "首字延迟 P95", "ms", LIVE_TTFT, VLLM_TTFT)
TTFT_COUNT = Signal("ttft_count", "首字样本数（估计）", "次", LIVE_TTFT, VLLM_TTFT, "count", 1)
GATEWAY_QUEUE = "triage_inference_gateway_queue_seconds"
QUEUE = Signal("queue", "网关排队 P95", "ms", GATEWAY_QUEUE, GATEWAY_QUEUE)
ENGINE_QUEUE = Signal("engine_queue", "引擎排队 P95", "ms", None, "vllm:request_queue_time_seconds")
ENGINE_MEAN = Signal("engine_mean", "引擎排队平均耗时", "ms", None, ENGINE_QUEUE.vllm, "avg")
ENGINE_WAITING = Signal("engine_waiting", "引擎有等待的采样次数", "次", "triage_inference_engine_queue_probes_total", None, "waiting", 1)
ENGINE_PROBES = Signal("engine_probes", "引擎队列有效采样次数", "次", "triage_inference_engine_queue_probes_total", None, "counter", 1)
PREFILL = Signal("prefill", "Prefill 耗时 P95", "ms", "triage_inference_prefill_seconds", "vllm:request_prefill_time_seconds")
PREFILL_MEAN = Signal("prefill_mean", "Prefill 平均耗时", "ms", None, PREFILL.vllm, "avg")
PREFILL_COMPUTED = Signal("prefill_computed", "每请求新计算 Prefill token", "token", None,
                          "vllm:request_prefill_kv_computed_tokens", "avg", 1)
CHARS = Signal("input_chars", "平均输入长度", "字符", "triage_inference_input_characters", None, "avg", 1)
TOKENS = Signal("input_tokens", "平均输入长度", "token", None, "vllm:request_prompt_tokens", "avg", 1)
KV = Signal("kv_usage", "平均 KV Cache 占用", "%", None, "vllm:kv_cache_usage_perc", "gauge", 100)
ITL = Signal("itl", "出字间隔 P95", "ms", "triage_inference_itl_seconds", "vllm:inter_token_latency_seconds")


class LiveSource(NoArguments):
    source: str = Field(min_length=1, max_length=120,
                        description="Exact Prometheus job ID from sources, given alone without instance or evidence ID.")


def duration_seconds(value: str) -> int:
    match = re.fullmatch(r"([1-9]\d{0,3})(s|m|h)", value)
    if not match:
        raise ValueError("时间窗示例：45s、5m 或 1h。")
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if not 15 <= seconds <= 86400:
        raise ValueError("查询时间范围必须在 15 秒至 24 小时内。")
    return seconds


class LivePrometheus:
    def __init__(self, url: str, window: str, offset: str | None, job: str | None = None, anchor: float | None = None,
                 *, use_environment: bool = True, include_lab: bool = True, allow_empty: bool = False,
                 discover: bool = True, allow_unavailable: bool = False):
        address = urlsplit(url.strip())
        if address.scheme not in ("http", "https") or not address.hostname or address.username or address.password or address.query or address.fragment:
            raise ValueError("填写 Prometheus HTTP(S) 服务地址，访问令牌请通过环境变量提供。")
        self.url = url.strip().rstrip("/")
        self.window = duration_seconds(window)
        self.offset = duration_seconds(offset) if offset else self.window
        if self.offset < self.window:
            raise ValueError("基线偏移需至少一个窗口，以免两个窗口重叠。")
        self.anchor = time.time() if anchor is None else anchor
        self.job = job
        self.include_lab = include_lab
        token = os.environ.get("TRIAGE_PROMETHEUS_TOKEN") if use_environment else None
        loopback = address.hostname in ("localhost", "127.0.0.1", "::1")
        self.http = httpx.Client(timeout=5, follow_redirects=False, trust_env=use_environment and not loopback,
                                 headers={"Authorization": f"Bearer {token}"} if token else None)
        self.jobs: dict[str, str] = {}
        try:
            if discover:
                try:
                    self.refresh_jobs()
                except ValueError:
                    if not allow_unavailable:
                        raise
            if not self.jobs and not allow_empty:
                raise ValueError("Prometheus 未发现所选推理服务或抓取目标。请核对 job 标签和采集配置。")
        except BaseException:
            self.http.close()
            raise

    def refresh_jobs(self) -> None:
        if self.job:
            selector = "{job=" + json.dumps(self.job) + "}"
        elif not self.include_lab:
            selector = '{triage_environment!="lab"}'
        else:
            selector = ""
        sources = [("local", f"{LIVE_TTFT}_count"), ("vllm", f"{VLLM_TTFT}_count"),
                   ("local", "triage_inference_backend_ready")]
        if self.job:
            sources.append(("unknown", "up"))
        found = {}
        for kind, metric in sources:
            for series in self.query(f"count by(job) ({metric}{selector})"):
                name = series.get("metric", {}).get("job")
                if isinstance(name, str) and 0 < len(name) <= 120 and (self.job is None or name == self.job):
                    found.setdefault(name, kind)
        self.jobs = found

    def close(self):
        self.http.close()

    def query(self, expression: str) -> list[dict]:
        return self.get_series("query", expression, {"time": f"{self.anchor:.3f}"}, "vector")

    def query_range(self, expression: str, start: int, end: int, step: int) -> list[dict]:
        return self.get_series("query_range", expression, {"start": start, "end": end, "step": step}, "matrix")

    def get_series(self, endpoint: str, expression: str, timing: dict, expected: str) -> list[dict]:
        try:
            response = self.http.get(self.url + "/api/v1/" + endpoint, params={
                "query": expression, **timing, "timeout": "4s",
            })
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "success" or data["data"]["resultType"] != expected:
                raise ValueError("Prometheus 没有返回可用的指标序列。")
            return data["data"]["result"]
        except (httpx.HTTPError, KeyError, TypeError) as error:
            raise ValueError("读取 Prometheus 失败，请检查地址、权限和服务状态。") from error

    def inventory(self) -> list[dict]:
        return [{"id": key, "title": key, "type": "Prometheus 实测 · " + kind} for key, kind in self.jobs.items()]

    def value(self, expr: str) -> float | None:
        rows = self.query(expr)
        if not rows:
            return None
        value = float(rows[0]["value"][1])
        return round(value, 2) if math.isfinite(value) else None

    def expression(self, signal: Signal, job: str, age: int, *, instance: str | None = None,
                   group_instances: bool = False, seconds: int | None = None) -> str | None:
        kind = self.jobs[job]
        family = signal.local if kind == "local" else signal.vllm if kind == "vllm" else None
        if not family:
            return None
        labels = [f"job={json.dumps(job, ensure_ascii=False)}"]
        if signal.method == "waiting":
            labels.append('state="waiting"')
        elif (kind == "local" and signal.method != "counter") or signal is QUEUE:
            labels.append('request_kind="chat"')
        if instance is not None:
            labels.append(f"instance={json.dumps(instance, ensure_ascii=False)}")
        selector = "{" + ",".join(labels) + "}"
        range_expr = selector + f"[{seconds or self.window}s]" + (f" offset {age}s" if age else "")
        group = " by(instance)" if group_instances else ""
        if signal.method == "count":
            expr = f"sum{group}(increase({family}_count{range_expr}))"
        elif signal.method in ("waiting", "counter"):
            expr = f"sum{group}(increase({family}{range_expr}))"
        elif signal.method == "avg":
            expr = f"sum{group}(increase({family}_sum{range_expr})) / sum{group}(increase({family}_count{range_expr}))"
        elif signal.method == "gauge":
            expr = f"avg(avg_over_time({family}{range_expr}))"
        else:
            bucket_labels = "instance,le" if group_instances else "le"
            expr = f"histogram_quantile(0.95, sum by({bucket_labels}) (increase({family}_bucket{range_expr})))"
            if signal is QUEUE:
                # The original gateway exported this same wait under a shorter metric name.
                legacy = f"histogram_quantile(0.95, sum by({bucket_labels}) (increase(triage_inference_queue_seconds_bucket{range_expr})))"
                expr = f"({expr}) or ({legacy})"
        return f"({expr}) * {signal.factor}" if signal.factor != 1 else expr

    def read(self, source: str, signals: tuple[Signal, ...]) -> dict:
        if source not in self.jobs:
            raise ValueError("选择有效的 Prometheus 来源：" + "、".join(self.jobs))

        def collect(signal: Signal) -> dict:
            current_expr = self.expression(signal, source, 0)
            baseline_expr = self.expression(signal, source, self.offset)
            current = self.value(current_expr) if current_expr else None
            baseline = self.value(baseline_expr) if baseline_expr else None
            show = lambda value: f"{value:g} {signal.unit}" if value is not None else "缺数据"
            return {"id": f"M:{signal.key}", "kind": "live_metric", "title": signal.label, "unit": signal.unit,
                    "current": current, "baseline": baseline, "detail": f"基线 {show(baseline)} → 当前 {show(current)}",
                    "query": current_expr, "baseline_query": baseline_expr, "time": self.anchor,
                    "window_seconds": self.window, "baseline_offset_seconds": self.offset}

        with ThreadPoolExecutor(max_workers=min(4, len(signals))) as workers:
            return {"source": source, "evidence": list(workers.map(collect, signals))}

    def tools(self) -> dict[str, StructuredTool]:
        groups = [
            ("read_ttft", "Measure the change in time to first token (TTFT) and request sample counts.", (TTFT, TTFT_COUNT)),
            ("read_queue", "Separate gateway admission latency from native engine queue latency or observed queue activity.",
             (QUEUE, ENGINE_QUEUE, ENGINE_WAITING, ENGINE_PROBES)),
            ("read_prefill", "Check prefill processing latency and input length as causes of slower first token.", (PREFILL, CHARS, TOKENS)),
            ("read_decode", "Check output token delay and KV cache pressure.", (ITL, KV)),
        ]

        def wrapped(signals):
            def read(source: str) -> dict:
                return self.read(source, signals)
            return read

        from .instances import instance_tools
        from .live_health import health_tool
        from .queue_pressure import pressure_tool

        metrics = {name: StructuredTool.from_function(wrapped(signals), name=name, description=description,
                                                       args_schema=LiveSource)
                   for name, description, signals in groups}
        return {**metrics, **instance_tools(self), "read_instance_health": health_tool(self),
                "read_queue_pressure": pressure_tool(self)}


def comparable_ttft(fields: dict) -> bool:
    ttft, n = fields.get("M:ttft", {}), fields.get("M:ttft_count", {})
    return (ttft.get("current") is not None and ttft.get("baseline") is not None
            and min(n.get("current") or 0, n.get("baseline") or 0) >= 3)


def summarize_live(evidence: dict[str, dict]) -> list[str]:
    lines = []
    for source, fields in evidence.items():
        if source == "runbooks":
            continue
        ttft = fields.get("M:ttft", {})
        if not ttft:
            continue
        current, baseline = ttft.get("current"), ttft.get("baseline")
        if not comparable_ttft(fields):
            observed = f"当前 TTFT P95 {current:g} ms，" if current is not None else ""
            lines.append(f"{source}：{observed}两窗口的可比样本不足，根因待查。")
            continue
        delta = current - baseline
        if delta <= max(5.0, baseline * 0.05):
            lines.append(f"{source}：该窗口未看到明显的 TTFT P95 上升（{baseline:g} → {current:g} ms）。")
            continue
        signals = []
        for key, label in [("queue", "网关排队"), ("engine_queue", "引擎排队"), ("prefill", "Prefill"),
                           ("input_chars", "输入长度"), ("input_tokens", "输入长度")]:
            metric = fields.get(f"M:{key}", {})
            low, high = metric.get("baseline"), metric.get("current")
            if low is not None and high is not None and high - low > max(5.0, low * 0.2):
                signals.append(label)
        detail = "、".join(dict.fromkeys(signals)) + "同期上升，值得继续核查" if signals else "已采指标不足以确认原因"
        lines.append(f"{source}：TTFT P95 {baseline:g} → {current:g} ms，{detail}。")
    return lines or ["未取得可比较的 TTFT 收集结果。"]
