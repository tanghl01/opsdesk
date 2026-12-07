"""Define what a scoped monitoring signal can support or narrow down."""

import re
from math import isfinite

from .ops_catalog import DOMAINS, PROBES, metric_query

LAYER_TITLES = {
    "http": "HTTP 请求受影响",
    "inference": "推理引擎排队与后端就绪",
    "first_token": "首字延迟",
    "traffic": "入口请求量上升",
    "gateway": "网关排队变长",
    "prefill": "Prefill 变慢",
    "decode": "出字间隔变长",
}
DIRECT = {
    "http": ("http_5xx", "http_p95", "http_502", "http_429", "http_500", "http_503", "http_504"),
    "availability": ("probe_ok",),
    "dns": ("dns_errors", "dns"),
    "tls": ("cert_expiry",),
    "network": ("network_retrans", "network_drops"),
    "cpu": ("cpu",),
    "memory": ("memory", "oom"),
    "storage": ("disk_free", "inode_free", "disk_io"),
    "kubernetes": ("pod_waiting", "pod_pending", "pod_restarts", "deploy_gap"),
    "deploy": ("deploy_gap",),
    "postgres": ("pg_connections", "pg_deadlocks", "pg_lag"),
    "mysql": ("mysql_running", "mysql_waits", "mysql_errors"),
    "systemd": ("systemd_failed",),
    "redis": ("redis_hit", "redis_evicted"),
    "messaging": ("kafka_lag", "rabbit_ready"),
    "inference": ("engine_p95", "engine_ready"),
    "first_token": ("ttft",),
    "monitoring": ("scrape",),
    "traffic": ("http_rps", "arrival_rps"),
    "gateway": ("gateway_p95",),
    "prefill": ("prefill_p95",),
    "decode": ("itl_p95",),
}
SAMPLE_PROBES = {
    "http_p95": "http_latency_samples", "ttft": "ttft_samples", "engine_p95": "engine_samples",
    "gateway_p95": "gateway_samples", "prefill_p95": "prefill_samples", "itl_p95": "itl_samples",
}
MIN_HISTOGRAM_SAMPLES = 20

FOCUSED_SIGNALS = (
    (r"抓取.*(?:失败|中断|掉线|断联)|采集.*(?:断联|断开|中断|失联|掉线|失败)|target.?down|scrap.*(?:fail|down)",
     "monitoring", ("scrape", "probe_ok", "scrape_samples")),
    (r"实例(?:掉线|不健康|失联|不可用)|(?:健康检查|探测|探针)(?:失败|不通过)|可用副本|instance.*(?:unhealthy|down)",
     "availability", ("probe_ok", "scrape", "deploy_gap")),
    (r"反复重启|容器重启|(?:pod|container).*restart|crashloop",
     "kubernetes", ("pod_restarts", "pod_waiting", "probe_ok")),
    (r"文件索引|\binode(?:s)?\b",
     "storage", ("inode_free", "inode_free_samples", "disk_free")),
    (r"磁盘|存储空间|filesystem|disk.*(?:full|space|free)",
     "storage", ("disk_free", "disk_free_samples", "inode_free")),
    (r"内存压力|内存不足|内存告急|memory.*(?:pressure|low)|\boom\b",
     "memory", ("memory", "oom", "memory_samples")),
    (r"\bcpu\b.*(?:使用率|饱和|告警|usage|saturat|high)|cpu(?:使用率|饱和)",
     "cpu", ("cpu", "cpu_samples", "http_rps")),
)


def alert_focus(text):
    codes = re.findall(r"(?:http[\s_-]*(500|502|503|504|5xx)(?!\d))|"
                       r"(?:(?<![A-Za-z0-9_])(500|502|503|504|5xx)(?![A-Za-z0-9_]))", text, flags=re.I)
    if codes:
        http = tuple(f"http_{code.lower() or bare.lower()}" for code, bare in codes)
        return [("http", (*dict.fromkeys(http), "http_rps", "http_p95"))]
    signals = [(domain, probes) for pattern, domain, probes in FOCUSED_SIGNALS if re.search(pattern, text, re.I)]
    if not signals and re.search(r"\bp95\b|请求(?:延迟|超时)|接口(?:变慢|延迟|超时)|gateway timeout", text, re.I):
        if not re.search(r"\b(?:ttft|prefill|itl)\b|首字|出字", text, re.I):
            signals.append(("http", ("http_p95", "http_latency_samples", "http_rps")))
    return signals


def domain_probes(domain, *, inference=False):
    direct = DIRECT[domain]
    if domain == "traffic":
        return ("arrival_rps",) if inference else ("http_rps",)
    return direct


def context_probes(domain):
    if domain == "prefill":
        return ("cache_reuse",)
    return tuple(key for key in DOMAINS.get(domain, ()) if key not in DIRECT[domain])


def planned_domains(domains):
    additional = []
    if "http" in domains or "inference" in domains:
        additional.append("traffic")
    if "inference" in domains:
        additional += ["first_token", "gateway", "prefill", "decode"]
    return list(dict.fromkeys([*domains, *additional]))


def observations_by_probe(rows):
    return {observation_key(row, row["probe"]): row for row in rows}


def observation_key(row, probe):
    return (row["source"], probe, row.get("end"), row.get("baseline_end"), row.get("metric_target", {}).get("id", "default"))


def coverage_gap(row, known):
    if any(row.get(window) is None for window in ("baseline", "current")):
        return "missing"
    sample_probe = SAMPLE_PROBES.get(row["probe"])
    if sample_probe:
        sample_row = known.get(observation_key(row, sample_probe), {})
        samples = [sample_row.get(window) for window in ("baseline", "current")]
        if None in samples:
            return "missing_samples"
        if min(samples) < MIN_HISTOGRAM_SAMPLES:
            return "low_samples"
    return None


def classify(state, title_for, measurements):
    present = state.get("domains", list(dict.fromkeys(book["domain"] for book in state["runbooks"])))
    domains = planned_domains(present)
    rows = state["evidence"]
    known = observations_by_probe(rows)
    found = []
    for domain in domains:
        probes = domain_probes(domain, inference="inference" in domains)
        groups = {"support": [], "counter": [], "context": [], "gaps": []}
        covered = set()
        for row in rows:
            key = row["probe"]
            if key not in probes:
                if key in context_probes(domain) and row.get("current") is not None:
                    groups["context"].append(row["id"])
                continue
            gap = coverage_gap(row, known)
            if gap:
                groups["gaps"].append({"evidence": row["id"], "probe": key, "reason": gap})
                continue
            passed, _, upper = measurements(row)
            if domain == "traffic":
                # Falling volume does not support a hypothesis about an increase.
                passed = row["current"] <= upper
            if passed is not None:
                covered.add(key)
                groups["counter" if passed else "support"].append(row["id"])
        support, counter = groups["support"], groups["counter"]
        status = ("mixed" if support and counter else "supported" if support else
                  "narrowed" if counter else "unverified")
        untested = [key for key in probes if key not in covered]
        found.append({"title": LAYER_TITLES[domain] if domain in LAYER_TITLES else title_for(domain),
                      "domain": domain, "kind": "impact" if domain in ("http", "first_token") else "cause",
                      "status": status, **groups, "untested": untested,
                      "untested_titles": [PROBES[key].title for key in untested]})
    return found


def verify_batch(requests, records, *, end, window, baseline_end, metric_routes=None):
    expected = {(item["id"], item["job"], item["probe"]) for item in requests}
    received = {(row["id"], row["source"], row["probe"]) for row in records}
    if expected != received or len(records) != len(expected):
        raise ValueError("取证响应的指标编号或目标范围与请求不一致。")
    for row in records:
        if metric_routes and row["probe"] in PROBES:
            target = metric_routes.for_probe(row["probe"])
            if row.get("metric_target") != target.public():
                raise ValueError("取证响应的指标目标与服务目录不一致。")
            expected_query = metric_query(row["probe"], row["source"], window,
                                          labels=row["metric_target"]["labels"], native=target.native)
            if row.get("query") != expected_query or row.get("baseline_query") != expected_query:
                language = target.native.query_label if target.native else "PromQL"
                raise ValueError(f"取证响应的 {language} 与已授权的查询不一致。")
        if (row.get("start") != end - window or row.get("end") != end or
                row.get("baseline_end") != baseline_end or row.get("baseline_start") != baseline_end - window):
            raise ValueError("取证响应的基线或故障时段与请求不一致。")
        if any(value is not None and (type(value) not in (int, float) or not isfinite(value))
               for value in (row.get("baseline"), row.get("current"))):
            raise ValueError("取证响应有无效数值。")


def probe_names(keys):
    return "、".join(PROBES[key].title for key in keys)
