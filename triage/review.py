"""Evidence gates and action selection shared by both planner modes."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    lines: tuple[tuple[str, float, str], ...]
    event: str
    tool: str
    runbook: str
    search: str


RULES = [
    Rule("prefill_saturation", "Prefill 池排队成为首字瓶颈",
         (("prefill_queue", 300, "min"), ("prefill_gpu", 88, "min"), ("input_tokens", 5000, "min")),
         "p_busy", "read_worker_events", "RB-P01", "prefill queue input_tokens 长输入 排队 预填充"),
    Rule("prefix_cache_regression", "提示词改版导致前缀缓存复用下降",
         (("prefix_hit", -30, "delta_max"), ("prefill_gpu", 85, "max"), ("ttft", 600, "min")),
         "template_change", "read_deployments", "RB-C01", "prefix cache hit template 前缀 缓存 命中 发布 模板"),
    Rule("kv_transfer", "跨机柜 KV 传输链路异常",
         (("transfer", 180, "min"), ("retransmits", 70, "min"), ("prefill_queue", 220, "max")),
         "cross_rack", "read_fabric", "RB-N01", "PD transfer fabric network rack retransmits 传输 重传 跨机柜"),
    Rule("decode_kv_pressure", "Decode KV 空间不足引发抢占",
         (("decode_kv", 90, "min"), ("preemptions", 5, "min"), ("itl", 85, "min")),
         "d_kv_pressure", "read_worker_events", "RB-D01", "decode KV preemptions itl 显存 抢占 卡顿"),
]
FALLBACK_SEARCH = "missing insufficient telemetry 证据不足 采样缺失 补采"


def metric_candidates(evidence: list[dict]) -> list[Rule]:
    indexed = {item["id"]: item for item in evidence if item["kind"] == "metric"}

    def satisfied(key: str, limit: float, comparison: str) -> bool:
        value = indexed.get(f"M:{key}")
        if value is None:
            return False
        current = value["current"]
        if comparison == "min":
            return current >= limit
        if comparison == "max":
            return current <= limit
        return current - value["baseline"] <= limit

    return [rule for rule in RULES if all(satisfied(*signal) for signal in rule.lines)]


def review_evidence(evidence: list[dict]) -> tuple[list[dict], list[Rule]]:
    known = {item["id"]: item for item in evidence}
    supported = []
    unverified = []
    for rule in metric_candidates(evidence):
        event = f"E:{rule.event}"
        if event not in known or rule.runbook not in known:
            unverified.append(rule)
            continue
        supported.append({
            "id": rule.id,
            "title": rule.title,
            "citations": [f"M:{key}" for key, _, _ in rule.lines] + [event, rule.runbook],
            "action": known[rule.runbook]["action"],
        })
    return supported, unverified
