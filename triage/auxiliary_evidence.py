"""Extract bounded diagnostic context without retaining source text or identifiers."""

import re
from collections import Counter
from itertools import islice

SAMPLE_LIMIT = 20
LOG_PATTERNS = {
    "network": re.compile(r"\b(?:connection (?:timed out|timeout|refused|reset)|i/o timeout|broken pipe)\b", re.I),
    "dns": re.compile(r"\b(?:no such host|name resolution|nxdomain|servfail|getaddrinfo)\b", re.I),
    "tls": re.compile(r"\b(?:tls handshake|ssl handshake|certificate (?:has )?expired|x509:)", re.I),
    "memory": re.compile(r"\b(?:oomkiller|oomkilled|out of memory|cannot allocate memory)\b", re.I),
    "storage": re.compile(r"\b(?:no space left on device|disk quota exceeded|disk full)\b", re.I),
    "postgres": re.compile(r"\b(?:remaining connection slots|too many clients already|sqlstate\s*53300)\b", re.I),
}
# These corroborating probes are eligible within the original service scope and time windows.
CLUES = {
    "network": ("连接超时或中断", "network", ("network_retrans", "network_drops")),
    "dns": ("域名解析错误", "dns", ("dns_errors", "dns")),
    "tls": ("TLS 握手或证书错误", "tls", ("cert_expiry",)),
    "memory": ("内存不足", "memory", ("oom", "memory")),
    "storage": ("磁盘空间不足", "storage", ("disk_free", "inode_free")),
    "postgres": ("PostgreSQL 连接数受限", "postgres", ("pg_connections",)),
    "release": ("发布标记", "deploy", ("deploy_gap", "deploy_changes")),
    "rollback": ("回滚标记", "deploy", ("deploy_gap", "deploy_changes")),
    "config_change": ("配置变更标记", "deploy", ("deploy_gap", "deploy_changes")),
    "change_marker": ("变更标记", "deploy", ("deploy_gap", "deploy_changes")),
}
CHANGE_TAGS = {"deploy": "release", "release": "release", "rollback": "rollback",
               "config": "config_change", "config-change": "config_change"}


def unsigned(value):
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**64 else None


def in_window(value, factor, start, end):
    stamp = unsigned(value)
    return stamp / factor if stamp is not None and start <= stamp / factor <= end else None


def samples(key, payload):
    if key != "changes" and not isinstance(payload, dict):
        raise ValueError("预期样本响应对象。")
    if key == "logs":
        data = payload["data"]
        if (not isinstance(data, dict) or payload.get("status", "success") != "success"
                or data.get("resultType", "streams") != "streams" or not isinstance(data.get("result"), list)):
            raise ValueError("预期日志流响应。")
        for stream in data["result"]:
            if not isinstance(stream, dict) or not isinstance(stream.get("values"), list):
                raise ValueError("预期日志流条目。")
            yield from stream["values"]
    else:
        if key == "traces":
            payload = payload.get("traces", [] if isinstance(payload.get("metrics"), dict) else None)
        if not isinstance(payload, list):
            raise ValueError("预期样本列表。")
        yield from payload


def summarize(key, payload, start, end):
    returned = list(islice(samples(key, payload), SAMPLE_LIMIT))
    times, durations = [], []
    categories = Counter()
    for row in returned:
        if key == "logs":
            if not isinstance(row, list) or len(row) < 2 or not isinstance(row[1], str):
                continue
            stamp = in_window(row[0], 1_000_000_000, start, end)
            if stamp is not None:
                categories.update(name for name, pattern in LOG_PATTERNS.items() if pattern.search(row[1][:4000]))
        elif isinstance(row, dict):
            if key == "traces":
                stamp = in_window(row.get("startTimeUnixNano"), 1_000_000_000, start, end)
                duration = unsigned(row.get("durationMs"))
                if stamp is not None and duration is not None and duration <= 2**32 - 1:
                    durations.append((duration, stamp))
            else:
                stamp = in_window(row.get("time"), 1000, start, end)
                if stamp is not None:
                    tags = row.get("tags")
                    known = {CHANGE_TAGS[tag.strip().lower()] for tag in tags[:32]
                             if isinstance(tag, str) and len(tag) <= 32 and tag.strip().lower() in CHANGE_TAGS} if isinstance(tags, list) else set()
                    categories.update(known or {"change_marker"})
        else:
            continue
        if stamp is not None:
            times.append(stamp)
    return {
        "returned_samples": len(returned),
        "at_limit": len(returned) == SAMPLE_LIMIT,
        "timed_samples": len(times),
        "first_at": min(times, default=None),
        "last_at": max(times, default=None),
        "categories": [{"kind": name, "label": CLUES[name][0], "count": count}
                       for name, count in sorted(categories.items(), key=lambda item: (-item[1], item[0]))],
        "slowest_trace": dict(zip(("duration_ms", "at"), max(durations))) if durations else None,
    }


def clue_targets(evidence):
    """Yield evidence-linked domains and bounded probes for each observed clue."""
    for row in evidence:
        context = row.get("diagnostic_context") or {}
        for category in context.get("categories", ()):
            clue = CLUES.get(category["kind"])
            if clue:
                yield row, clue[1], clue[2]
        if context.get("slowest_trace"):
            yield row, "http", ("http_p95", "http_latency_samples")


def context_label(context):
    parts = [f'{item["label"]} {item["count"]} 条' for item in context["categories"]]
    if context["slowest_trace"]:
        parts.append(f'最长错误链路 {context["slowest_trace"]["duration_ms"]} ms')
    return "、".join(parts)
