"""Offer scoped response steps selected from verified operational signals."""

from .ops_catalog import PROBES

ACTIONS = {
    "verify_external_probe": (
        "availability", "probe_ok", "核对外部探测与后端健康",
        "用同一路由和同一时段核对外部探测、后端就绪和用户请求，检查受影响的实例及入口。",
        "先核对探测目标和实际流量覆盖，再判断探测失败影响哪个服务范围。",
    ),
    "verify_scrape_path": (
        "monitoring", "scrape", "核对监控采集链路",
        "检查采集目标、Exporter 进程和连接状态，再用独立探测或请求结果判断业务健康。",
        "采集失败只支持采集链路异常；业务是否可用按独立探测和实际请求核实。",
    ),
    "trace_gateway_wait": (
        "gateway", "gateway_p95", "拆分网关等待",
        "按受影响路由对齐网关在途请求、并发上限和上游连接等待。",
        "先确认告警路由和网关指标覆盖同一批请求。若上游连接已占满，先查后端就绪和连接池。",
    ),
    "compare_backend_health": (
        "inference", "engine_ready", "核查异常后端就绪状态",
        "逐个核对后端就绪探测、实际承接流量和近期重启，再决定是否需要摘除异常端点。",
        "由值班人员确认单个端点与探测结果一致，并确认剩余后端有承载余量。",
    ),
    "compare_engine_queues": (
        "inference", "engine_p95", "核查引擎排队分布",
        "按后端对齐引擎等待和在途请求，区分单实例倾斜与整体处理能力不足。",
        "先核对每个实例的样本数及流量分布，分流前确认备用容量，并保留对照实例。",
    ),
    "compare_prefill_work": (
        "prefill", "prefill_p95", "核查 Prefill 计算量",
        "对照请求输入长度、前缀缓存命中和新计算量，确认是否由请求组合变化造成。",
        "比较相近输入长度和请求类型的窗口。若证据只覆盖 Prefill，继续核对输入和缓存两个方向。",
    ),
    "check_cache_routing": (
        "prefill", "prefill_p95", "核查缓存复用与路由",
        "优先核对前缀缓存命中下降是否与路由调整或缓存驱逐同窗，按输入长度分组比较 Prefill。",
        "发现变化集中在可回退的路由配置后，由值班人员选择小范围对照；同步观察首字延迟与后端排队。",
    ),
    "check_new_release": (
        "deploy", "deploy_gap", "核对刚发布版本",
        "先比较新旧版本的可用副本和用户侧错误，确认影响是否集中在变更后的版本。",
        "核对已登记的发布时点、版本和受影响范围，再由值班人员决定是否暂停扩大灰度。",
    ),
    "inspect_database_connections": (
        "postgres", "pg_connections", "核对连接池与数据库等待",
        "对照应用连接池等待、数据库活动连接和等待事件，确定压力来自哪些客户端或事务。",
        "同时比较请求量与可用连接上限，避免把短时流量变化当成连接泄漏。",
    ),
}


def cache_context(row, evidence):
    return next((item for item in evidence
                 if item["probe"] == "cache_reuse" and item["source"] == row["source"]
                 and item.get("metric_target") == row.get("metric_target")
                 and item["end"] == row["end"] and item["baseline_end"] == row["baseline_end"]
                 and item["baseline"] is not None and item["current"] is not None
                 and item["baseline"] - item["current"] >= 5), None)


def release_context(row, evidence):
    for item in evidence:
        if item["probe"] != "changes" or item["source"] != row["source"] or item["end"] != row["end"]:
            continue
        categories = (item.get("diagnostic_context") or {}).get("categories", ())
        if any(clue["kind"] == "release" for clue in categories):
            return item
    return None


def available_actions(results, evidence):
    by_id = {row["id"]: row for row in evidence}
    by_layer = {item["domain"]: item for item in results}
    choices = {}
    for identifier, (domain, probe, title, action, prerequisite) in ACTIONS.items():
        support = [by_id[key] for key in by_layer.get(domain, {}).get("support", ()) if by_id[key]["probe"] == probe]
        references, context = [], []
        for row in support:
            if identifier == "check_cache_routing":
                clue = cache_context(row, evidence)
            elif identifier == "check_new_release":
                clue = release_context(row, evidence)
            else:
                references.append(row["id"])
                continue
            if clue:
                references.append(row["id"])
                context.append(clue["id"])
        if references:
            choices[identifier] = {"domain": domain, "title": title, "action": action, "prerequisite": prerequisite,
                                   "evidence": references, "context": list(dict.fromkeys(context))}
    return choices


def step_for(item, books, choices, chosen=None, *, preferred_evidence=()):
    domain = item["domain"]
    supported = item["support"]
    if supported:
        options = [(key, action) for key, action in choices.items() if action["domain"] == domain]
        matched = next(((key, action) for key, action in options if key == chosen), None)
        if matched is None and options:
            matched = max(options, key=lambda pair: len(pair[1]["context"]))
        if matched:
            key, action = matched
            # Report the actual supporting set for the chosen action, including any model-selected subset.
            references = [value for value in preferred_evidence if value in action["evidence"]] or action["evidence"]
            return {**action, "id": key, "mode": "supported", "evidence": references}
        book = next((entry for entry in books if entry["domain"] == domain and entry.get("action")), None)
        return {"domain": domain, "title": item["title"], "mode": "supported",
                "evidence": list(preferred_evidence) or supported, "context": item["context"],
                "action": book["action"] if book else "对照同窗指标，按受影响路由或实例核对异常来源。",
                "prerequisite": "先确认所覆盖的实例和时间窗，再根据现场证据决定处置。",
                "runbook_id": book["id"] if book else None}
    probes = [PROBES[key].title for key in item["untested"]]
    if not probes:
        return None
    return {"domain": domain, "title": item["title"], "mode": "investigate", "evidence": [],
            "context": item["context"], "action": "补查" + "、".join(probes) + "。",
            "prerequisite": "核对查询范围，并补齐可比较的基线和故障窗样本。"}


def prioritized_steps(results, rows, books, *, selection=None):
    causes = [item for item in results if item["kind"] == "cause"]
    order = [selection.primary, selection.follow_up] if selection else []
    rank = {domain: index for index, domain in enumerate(order)}
    causes.sort(key=lambda item: (rank.get(item["domain"], len(rank)), -len(item["support"])))
    choices = available_actions(causes, rows)
    steps = []
    for item in causes:
        preferred = selection.support if selection and selection.primary == item["domain"] else ()
        step = step_for(item, books, choices, selection.action if preferred else None, preferred_evidence=preferred)
        if step:
            steps.append(step)
        if len(steps) == 2:
            break
    impact = next((item for item in results if item["domain"] == "http" and item["support"]), None)
    if impact and not any(item["support"] for item in causes):
        steps.insert(0, {"domain": "http", "title": "按受影响路由核查网关和上游", "mode": "investigate",
                         "evidence": impact["support"], "context": impact["context"],
                         "action": "从异常状态码和路由查网关的上游超时、连接拒绝和后端就绪，再对照应用错误。",
                         "prerequisite": "先保留正常路由作为对照，核对入口、应用和依赖是否在同一故障窗出现异常。"})
    return steps[:2]
