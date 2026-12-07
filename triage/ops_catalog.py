"""Runbook taxonomy and read-only Prometheus probes for general operations."""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Probe:
    key: str
    title: str
    query: str
    unit: str = ""
    direction: str = "up"
    noise: float = 0
    ceiling: float | None = None
    floor: float | None = None


def percent(key, title, query, *, direction="up", floor=None, ceiling=None):
    return Probe(key, title, query, "%", direction, 2, ceiling, floor)


def http_status_count(match, by=""):
    return " or ".join(f'sum{by}(increase(http_requests_total@S{{{label}=~"{match}"}}$r))'
                       for label in ("status", "code", "status_code"))


def http_status_ratio(match, by=""):
    all_statuses = http_status_count("[1-5]..", by)
    matched = http_status_count(match, by)
    return f"100 * (({matched} or (0 * ({all_statuses}))) / (({all_statuses}) >= 10))"


INSTANCE_502 = Probe("http_502_instance", "HTTP 502 比例（按实例）", http_status_ratio("502", " by(instance)"), "%")
INSTANCE_METRICS = {
    "http_502": (INSTANCE_502, Probe("http_samples_instance", "HTTP 请求样本量（按实例）",
                                   http_status_count("[1-5]..", " by(instance)"), "次")),
    "scrape": (Probe("scrape_instance", "抓取成功率（按实例）",
                     "100 * avg by(instance)(avg_over_time(up@[$w]))", "%"),
               Probe("scrape_samples_instance", "抓取样本量（按实例）",
                     "sum by(instance)(count_over_time(up@[$w]))", "次")),
}
INSTANCE_PROBE_TARGETS = {probe.key: key for key, pair in INSTANCE_METRICS.items() for probe in pair}


def inference_histogram(key, title, series, engine_series=None):
    gateway = f'histogram_quantile(0.95, sum by(le)(increase({series}_bucket@S{{request_kind="chat"}}$r)))'
    gateway_samples = f'sum(increase({series}_count@S{{request_kind="chat"}}$r))'
    if engine_series:
        engine = f'histogram_quantile(0.95, sum by(le)(increase({engine_series}_bucket@$r)))'
        gateway = f"({engine} >= 0) or ({gateway} >= 0)"
        gateway_samples = f"(sum(increase({engine_series}_count@$r)) and on() ({engine} >= 0)) or {gateway_samples}"
    return (Probe(key + "_p95", title + " P95", f"1000 * ({gateway})", "ms", noise=20),
            Probe(key + "_samples", title + "样本数", gateway_samples, "次", "context"))


PROBES = {item.key: item for item in (
    percent("scrape", "抓取成功率", '100 * avg(avg_over_time(up@[$w]))', direction="down", floor=99),
    Probe("scrape_samples", "抓取样本量", 'sum(count_over_time(up@[$w]))', "次", "context"),
    Probe("http_rps", "HTTP 请求速率", 'sum(rate(http_requests_total@[$w]))', "req/s", "either", 0.1),
    Probe("http_samples", "HTTP 请求样本量（估计）", 'sum(increase(http_requests_total@$r))', "次", "context"),
    Probe("http_latency_samples", "HTTP 延迟样本量（估计）", 'sum(increase(http_request_duration_seconds_count@$r)) or sum(increase(http_request_duration_seconds_bucket@S{le="+Inf"}$r))', "次", "context"),
    percent("http_success", "HTTP 2xx/3xx 比例", http_status_ratio("[23].."), direction="down"),
    percent("http_5xx", "HTTP 5xx 比例", http_status_ratio("5.."), ceiling=5),
    percent("http_500", "HTTP 500 比例", http_status_ratio("500"), ceiling=1),
    percent("http_502", "HTTP 502 比例", http_status_ratio("502"), ceiling=1),
    percent("http_503", "HTTP 503 比例", http_status_ratio("503"), ceiling=1),
    percent("http_504", "HTTP 504 比例", http_status_ratio("504"), ceiling=1),
    percent("http_429", "HTTP 429 比例", http_status_ratio("429")),
    Probe("http_p95", "HTTP 请求延迟 P95", '1000 * histogram_quantile(0.95, sum by(le)(increase(http_request_duration_seconds_bucket@$r)))', "ms", noise=20),
    percent("probe_ok", "外部探测成功率", '100 * min(avg_over_time(probe_success@$r))', direction="down", floor=99),
    Probe("probe_samples", "外部探测样本量", 'min(count_over_time(probe_success@$r))', "次", "context"),
    Probe("cert_expiry", "最短 TLS 证书剩余天数", 'min((min_over_time(probe_ssl_earliest_cert_expiry@$r) - time()) / 86400)', "天", "down", 1, floor=7),
    Probe("dns", "DNS 查询延迟 P95", '1000 * histogram_quantile(0.95, sum by(le)(increase(coredns_dns_request_duration_seconds_bucket@$r)))', "ms", noise=5),
    Probe("dns_errors", "DNS SERVFAIL 数", 'sum(increase(coredns_dns_responses_total@S{rcode="SERVFAIL"}$r))', "次"),
    Probe("network_retrans", "TCP 重传速率", 'sum(rate(node_netstat_Tcp_RetransSegs@$r))', "次/s", noise=0.1),
    Probe("network_drops", "网卡接收丢包速率", 'sum(rate(node_network_receive_drop_total@$r))', "次/s", noise=0.1),
    percent("cpu", "最繁忙主机 CPU 使用率", 'max(100 - 100 * avg by(instance)(rate(node_cpu_seconds_total@S{mode="idle"}$r)))', ceiling=90),
    Probe("cpu_samples", "CPU 观测样本量", 'min(count_over_time(node_cpu_seconds_total@S{mode="idle"}$r))', "次", "context"),
    percent("memory", "最低可用内存比例", 'min(100 * avg_over_time(node_memory_MemAvailable_bytes@$r) / avg_over_time(node_memory_MemTotal_bytes@$r))', direction="down", floor=10),
    Probe("memory_samples", "可用内存观测样本量", 'min(count_over_time(node_memory_MemAvailable_bytes@$r))', "次", "context"),
    Probe("oom", "主机 OOM 次数", 'sum(increase(node_vmstat_oom_kill@$r))', "次"),
    percent("disk_free", "最低文件系统可用容量", 'min(100 * avg_over_time(node_filesystem_avail_bytes@S{fstype!~"tmpfs|overlay|squashfs"}$r) / (avg_over_time(node_filesystem_size_bytes@S{fstype!~"tmpfs|overlay|squashfs"}$r) > 0))', direction="down", floor=10),
    Probe("disk_free_samples", "磁盘可用容量观测样本量", 'min(count_over_time(node_filesystem_avail_bytes@S{fstype!~"tmpfs|overlay|squashfs"}$r))', "次", "context"),
    percent("inode_free", "最低文件系统可用 inode", 'min(100 * avg_over_time(node_filesystem_files_free@S{fstype!~"tmpfs|overlay|squashfs"}$r) / (avg_over_time(node_filesystem_files@S{fstype!~"tmpfs|overlay|squashfs"}$r) > 0))', direction="down", floor=10),
    Probe("inode_free_samples", "文件索引节点观测样本量", 'min(count_over_time(node_filesystem_files_free@S{fstype!~"tmpfs|overlay|squashfs"}$r))', "次", "context"),
    percent("disk_io", "最忙磁盘 I/O 时间占比", '100 * max(rate(node_disk_io_time_seconds_total@$r))', ceiling=95),
    Probe("pod_restarts", "容器重启数", 'sum(increase(kube_pod_container_status_restarts_total@$r))', "次"),
    Probe("pod_waiting", "异常等待容器峰值", 'sum(max_over_time(kube_pod_container_status_waiting_reason@S{reason=~"CrashLoopBackOff|ImagePullBackOff|ErrImagePull|CreateContainerConfigError"}$r))', "个"),
    Probe("pod_pending", "待调度 Pod 峰值", 'sum(max_over_time(kube_pod_status_unschedulable@$r))', "个"),
    Probe("deploy_gap", "Deployment 不可用副本峰值", 'sum(max_over_time(kube_deployment_status_replicas_unavailable@$r))', "个"),
    Probe("deploy_changes", "Deployment 规格代际变化数", 'sum(changes(kube_deployment_metadata_generation@$r))', "次", "context"),
    Probe("pg_connections", "PostgreSQL 连接数", 'sum(avg_over_time(pg_stat_database_numbackends@$r))', "个", noise=2),
    Probe("pg_deadlocks", "PostgreSQL 死锁数", 'sum(increase(pg_stat_database_deadlocks@$r))', "次"),
    Probe("pg_transactions", "PostgreSQL 事务样本量（估计）", 'sum(increase(pg_stat_database_xact_commit@$r)) + sum(increase(pg_stat_database_xact_rollback@$r))', "次", "context"),
    Probe("pg_lag", "PostgreSQL 最长复制延迟", 'max(max_over_time(pg_replication_lag@$r))', "s", noise=1),
    Probe("mysql_running", "MySQL 运行中线程峰值", 'max(max_over_time(mysql_global_status_threads_running@$r))', "个", noise=2),
    Probe("mysql_waits", "MySQL InnoDB 行锁等待次数", 'sum(increase(mysql_global_status_innodb_row_lock_waits@$r))', "次"),
    Probe("mysql_errors", "MySQL 中止连接数", 'sum(increase(mysql_global_status_aborted_connects@$r))', "次"),
    Probe("systemd_failed", "失败的 systemd 单元峰值", 'sum(max_over_time(node_systemd_unit_state@S{state="failed"}$r))', "个"),
    Probe("redis_evicted", "Redis 淘汰键数", 'sum(increase(redis_evicted_keys_total@$r))', "个"),
    percent("redis_hit", "Redis 缓存命中率", '100 * sum(increase(redis_keyspace_hits_total@$r)) / ((sum(increase(redis_keyspace_hits_total@$r)) + sum(increase(redis_keyspace_misses_total@$r))) >= 10)', direction="down"),
    Probe("kafka_lag", "Kafka 消费组最大分区积压", 'max(max_over_time(kafka_consumergroup_lag@$r))', "条", noise=10),
    Probe("rabbit_ready", "RabbitMQ 最长待处理队列", 'max(max_over_time(rabbitmq_queue_messages_ready@$r))', "条", noise=10),
    percent("engine_ready", "推理后端探测就绪率", '100 * min(avg_over_time(triage_inference_backend_ready@$r))', direction="down", floor=99),
    Probe("engine_p95", "引擎排队 P95", '1000 * histogram_quantile(0.95, sum by(le)(increase(vllm:request_queue_time_seconds_bucket@$r)))', "ms", noise=20),
    Probe("engine_samples", "引擎排队样本量（估计）", 'sum(increase(vllm:request_queue_time_seconds_count@$r))', "次", "context"),
    Probe("ttft_samples", "首字样本量（估计）", 'sum(increase(vllm:time_to_first_token_seconds_count@$r)) or sum(increase(triage_inference_ttft_seconds_count@S{request_kind="chat"}$r))', "次", "context"),
    Probe("ttft", "首字延迟 P95", '1000 * (histogram_quantile(0.95, sum by(le)(increase(vllm:time_to_first_token_seconds_bucket@$r))) or histogram_quantile(0.95, sum by(le)(increase(triage_inference_ttft_seconds_bucket@S{request_kind="chat"}$r))))', "ms", noise=150),
    Probe("arrival_rps", "推理网关受理速率", 'sum(rate(triage_inference_arrivals_total@S{request_kind="chat"}$r))', "req/s", noise=0.1),
    *inference_histogram("gateway", "网关排队", "triage_inference_gateway_queue_seconds"),
    *inference_histogram("prefill", "Prefill 耗时", "triage_inference_prefill_seconds", "vllm:request_prefill_time_seconds"),
    *inference_histogram("itl", "出字间隔", "triage_inference_itl_seconds", "vllm:inter_token_latency_seconds"),
    Probe("cache_reuse", "前缀缓存命中率",
          '100 * sum(increase(vllm:prefix_cache_hits_total@$r)) / (sum(increase(vllm:prefix_cache_queries_total@$r)) >= 20)',
          "%", "context"),
)}

# Each domain ranks reusable evidence sources. Source text and next steps live in the runbook index.
DOMAINS = {
    "http": ("http_5xx", "http_p95", "http_502", "http_429", "http_rps"),
    "availability": ("probe_ok", "scrape", "http_5xx"),
    "dns": ("dns_errors", "dns", "probe_ok"),
    "tls": ("cert_expiry", "probe_ok"),
    "network": ("network_retrans", "network_drops", "probe_ok"),
    "cpu": ("cpu", "http_rps", "http_p95"),
    "memory": ("memory", "oom", "pod_restarts"),
    "storage": ("disk_free", "inode_free", "disk_io"),
    "kubernetes": ("pod_waiting", "pod_pending", "pod_restarts", "deploy_gap"),
    "deploy": ("deploy_gap", "deploy_changes", "http_5xx", "http_p95"),
    "postgres": ("pg_connections", "pg_deadlocks", "pg_lag"),
    "mysql": ("mysql_running", "mysql_waits", "mysql_errors"),
    "systemd": ("systemd_failed", "scrape", "probe_ok"),
    "redis": ("redis_hit", "redis_evicted"),
    "messaging": ("kafka_lag", "rabbit_ready"),
    "inference": ("ttft", "engine_p95", "engine_ready"),
    "monitoring": ("scrape", "probe_ok"),
}


def expression(probe: Probe, job: str, window: int, *, labels=None) -> str:
    selector = ",".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in (labels or {"job": job}).items())
    return (probe.query.replace("@S{", "{" + selector + ",").replace("@", "{" + selector + "}")
            .replace("$r", f"[{window}s]").replace("$w", str(window) + "s"))


def metric_query(key, job, window, *, labels=None, native=None):
    return native.query(key, window) if native else expression(PROBES[key], job, window, labels=labels)
