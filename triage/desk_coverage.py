"""Read-only data coverage at the same scope and time windows as a desk inquiry."""

import json
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter, time

import httpx

from .desk_services import scope_for
from .desk_sources import host_for, live_for
from .instances import number
from .ops_catalog import DOMAINS
from .ops_sources import OPTIONAL, collect, configured_source, optional_read
from .pilot_recovery import instance_snapshot
from .pilot_session import pilot_flow

CONNECTORS = {"logs": "loki", "traces": "tempo", "changes": "grafana"}
UNREADABLE_SIGNAL = {"denied", "timeout", "unavailable"}
INTAKE_RETRY_STATES = {"missing", "denied", "timeout", "unavailable", "not_configured"}


def source_error(error):
    cause = error.__cause__ or error
    if isinstance(cause, httpx.HTTPStatusError):
        status = cause.response.status_code
        return ("denied" if status in (401, 403) else "unavailable"), f"查询失败（HTTP {status}）"
    if isinstance(cause, httpx.TimeoutException):
        return "timeout", "查询超时"
    if isinstance(cause, httpx.ConnectError):
        return "unavailable", "连接失败"
    return "unavailable", str(error) if isinstance(error, ValueError) else "读取失败"


def signal_coverage(live, metric, labels, authorize=None):
    selector = metric + "{" + ",".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in labels.items()) + "}"

    def at(expression, end):
        if authorize and not authorize():
            raise PermissionError("目标服务权限已失效。")
        rows = live.get_series("query", expression, {"time": f"{end:.3f}"}, "vector")
        return number(rows[0]["value"][1]) if rows else None

    try:
        count_query = f"count(count_over_time({selector}[{live.window}s]))"
        count = at(count_query, live.anchor) or 0
        baseline = at(count_query, live.anchor - live.offset) or 0
        stamp = at(f"max(timestamp({selector}))", live.anchor) if count else None
        healthy = at(f"sum(last_over_time({selector}[{live.window}s]))", live.anchor) if metric == "up" and count else None
    except (ValueError, TypeError, KeyError, IndexError, httpx.HTTPError) as error:
        state, detail = source_error(error)
        return {"state": state, "detail": detail, "metric": metric}
    state = "ready" if count else "empty"
    if metric == "up" and count:
        if healthy is None:
            state = "missing"
        elif healthy == 0:
            state = "down"
        elif healthy < count:
            state = "degraded"
    return {"state": state, "metric": metric, "series": count, "baseline_series": baseline,
            "last_sample": stamp if stamp is not None and live.anchor - live.window < stamp <= live.anchor else None,
            **({"healthy_series": healthy} if metric == "up" else {})}


def instance_coverage(row, minimum):
    windows = {name: instance_snapshot(row, name) for name in ("current", "baseline")}
    active = {name for window in windows.values() for name in window["instances"]}
    active.update(name for window in windows.values() for name, count in window["instance_samples"].items() if count > 0)
    rows = []
    for name in sorted(active):
        samples = [window["instance_samples"].get(name) for window in windows.values()]
        present = all(name in window["instances"] for window in windows.values())
        state = ("missing" if None in samples else "low_samples" if min(samples) < minimum
                 else "ready" if present else "missing")
        rows.append({"instance": name, "samples": samples, "state": state})
    complete = all(window["complete"] for window in windows.values())
    states = set(row.get("instance_read_status", {}).values()) | set(row.get("instance_sample_status", {}).values())
    ready = sum(item["state"] == "ready" for item in rows)
    state = next((state for flag, state in (("denied", "denied"), ("timeout", "timeout"), ("failed", "unavailable"))
                  if flag in states), None)
    if state is None:
        state = ("missing" if not complete or not rows or any(item["state"] == "missing" for item in rows)
                 else "low_samples" if ready < len(rows) else "ready")
    return {"state": state, "ready": ready, "total": len(rows), "complete": complete, "instances": rows,
            "read_status": row.get("instance_read_status"), "sample_read_status": row.get("instance_sample_status")}


def metric_coverage(live, job, labels, domains, scope, *, authorize=lambda: True, audit=None, metric_routes=None,
                    requested_probes=None, requested_target=None):
    requirements = {rule.probe: rule for rule in scope.recovery} if scope else {}
    fallback = ("scrape", "scrape_samples") if not requirements and not domains else ()
    topical = [key for index, domain in enumerate(domains[:2]) for key in DOMAINS[domain][:3-index]]
    mapped = metric_routes.probes if metric_routes else ()
    keys = list(dict.fromkeys([*(scope.required_probes() if scope else ()), *mapped, *fallback, *topical]))
    if requested_probes is not None:
        desired = set(requested_probes)
        desired.update(requirements[key].sample_probe for key in requested_probes if key in requirements)
        keys = [key for key in keys if key in desired]
    if requested_target is not None:
        keys = [key for key in keys if metric_routes.for_probe(key).name == requested_target]
    if not keys:
        return []
    requests = [{"id": key, "probe": key, "job": scope.id if scope else job} for key in keys]
    rows = collect(live, requests, live.anchor - live.offset, live.anchor, scope=scope,
                   authorize=authorize, metric_labels=labels, audit=audit, metric_routes=metric_routes)
    by_key = {row["probe"]: row for row in rows}
    sample_probes = {rule.sample_probe for rule in requirements.values()}
    checks = []
    for row in rows:
        rule = requirements.get(row["probe"])
        sample = by_key[rule.sample_probe] if rule else None
        if row["probe"] in sample_probes and not rule:
            continue
        samples = [sample[key] for key in ("current", "baseline")] if sample else []
        statuses = set(row["read_status"].values()) | (set(sample["read_status"].values()) if sample else set())
        if "denied" in statuses:
            state = "denied"
        elif "not_configured" in statuses:
            state = "not_configured"
        elif "timeout" in statuses:
            state = "timeout"
        elif "failed" in statuses:
            state = "unavailable"
        elif row["current"] is None or row["baseline"] is None or None in samples:
            state = "missing"
        elif rule and min(samples) < rule.min_samples:
            state = "low_samples"
        else:
            state = "ready"
        instances = instance_coverage(row, rule.min_samples) if rule and rule.per_instance else None
        checks.append({key: row[key] for key in ("probe", "title", "unit", "current", "baseline", "query", "detail")} | {
            "required": rule is not None, "state": state, "min_samples": rule.min_samples if rule else None,
            "samples": samples, "metric_target": row.get("metric_target"),
            "read_status": row["read_status"], "sample_read_status": sample["read_status"] if sample else None,
            **({"instance_coverage": instances, "aggregate_state": state,
                "state": instances["state"] if state == "ready" else state} if instances else {}),
        })
    return checks


def team_coverage(store, identity, scope, window, offset, anchor, *, previous=None, retry_probe=None, retry_source=None,
                  retry_target=None):
    def authorized(catalog):
        return any(item.id == scope.id and item.can_operate(identity) for item in catalog.services)

    if previous and (not previous.get("metric_routes") or not previous.get("current")):
        raise ValueError("上次检查缺少已核对的数据源记录，请使用新窗口重新检查。")
    if retry_probe is not None:
        selected = next((row for row in (previous or {}).get("metrics", ()) if row["probe"] == retry_probe), None)
        if not selected or selected["state"] not in INTAKE_RETRY_STATES:
            raise ValueError("仅可在原窗口补查读取失败或缺测的指标。样本不足时请使用新窗口。")
    if retry_source is not None:
        selected = next((row for row in (previous or {}).get("sources", ()) if row["source"] == retry_source), None)
        if retry_source not in scope.sources or not selected or selected["state"] not in INTAKE_RETRY_STATES:
            raise ValueError("只可补查本次检查中读取失败或缺少配置的数据源。")
    prior = previous or {}
    old_targets = {row["id"]: row for row in prior.get("metric_targets", ())}
    if previous:
        old_targets["default"] = {"signal": previous["signal"]}
    if retry_target is not None:
        target = old_targets.get(retry_target)
        if not target or target["signal"]["state"] == "ready" or retry_target not in scope.metric_bindings():
            raise ValueError("只可补查上次检查中未通过的指标目标。")
    with pilot_flow(identity, scope, store, lambda _: None, kind="接入检查", anchor=anchor, window=window,
                    offset=offset, monitor=False, authorize_event=authorized,
                    expected_routes=previous["metric_routes"] if previous else None,
                    auxiliary_mode="recorded" if previous else "current",
                    connect_metrics=retry_source is None) as (live, _, _, options):
        end, baseline = live.anchor, live.anchor - live.offset
        authorize, audit = options["authorize"], options["audit"]
        routes = options["metric_routes"]
        labels = routes.readers["default"].labels
        job = labels["job"]
        if previous:
            old_targets["default"].update(routes.readers["default"].public())
        old_checks = {row["probe"]: row for row in prior.get("metrics", ())}
        old_sources = {row["source"]: row for row in prior.get("sources", ())}

        def check_target(reader):
            saved = old_targets.get(reader.name)
            if saved and saved["signal"]["state"] == "ready":
                return saved
            started = perf_counter()
            if reader.native:
                key = next((key for key in scope.required_probes() if routes.for_probe(key) is reader),
                           next(iter(reader.native.items)))
                row, = collect(live, [{"id": key, "probe": key, "job": scope.id}], baseline, end, **options)
                current = row["read_status"]["current"]
                return {**reader.public(), "signal": {
                    "state": "unavailable" if current == "failed" else current,
                    "metric": reader.native.query_label, "detail": row["detail"],
                }}
            health = (signal_coverage(reader.client, "up", reader.labels, authorize=authorize) if reader.client else
                      {"state": reader.error_state, "detail": reader.error, "metric": "up"})
            audit("up", "failed" if health["state"] == "unavailable" else health["state"],
                  baseline, end, perf_counter() - started, metric_target=reader.name)
            return {**reader.public(), "signal": health}

        targeted = retry_probe is not None or retry_source is not None or retry_target is not None
        if retry_target is not None:
            old_targets[retry_target] = check_target(routes.readers[retry_target])
            primary = old_targets["default"]
            layered = [old_targets[row["id"]] for row in prior.get("metric_targets", ())]
        elif targeted:
            primary = old_targets["default"]
            layered = prior.get("metric_targets", [])
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                primary, *layered = pool.map(check_target, routes.readers.values())
        signal = primary["signal"]
        requested_probes = [retry_probe] if retry_probe is not None else (
            [key for key, row in old_checks.items() if row["state"] in INTAKE_RETRY_STATES] if old_checks else None)
        default_unreadable = not layered and not primary.get("provider") and signal["state"] in UNREADABLE_SIGNAL
        fresh = [] if retry_source is not None or (retry_probe is None and default_unreadable) else metric_coverage(
            live, job, labels, (), scope, authorize=authorize, audit=audit, metric_routes=routes,
            requested_probes=requested_probes, requested_target=retry_target)
        old_checks.update({row["probe"]: row for row in fresh})
        checks = list(old_checks.values())
        requests = [{"id": key, "job": scope.id, "probe": key} for key, kind in CONNECTORS.items()
                    if kind in scope.sources and (not targeted or kind == retry_source)
                    and (kind not in old_sources or old_sources[kind]["state"] in INTAKE_RETRY_STATES)]
        rows = collect(live, requests, baseline, end, read_baseline=False, **options) if requests else []
        for row in rows:
            state = row["read_status"]["current"]
            source = CONNECTORS[row["probe"]]
            old_sources[source] = {"source": source, "samples": row["current"], "detail": row["detail"],
                                   "state": "unavailable" if state == "failed" else state}
        if not authorize():
            raise PermissionError("目标服务权限已失效。")
        return {"checked_at": time(), "scope": scope.id, "scope_revision": scope.revision(),
                "metric_provider": routes.readers["default"].native.provider if routes.readers["default"].native else "prometheus",
                "job": job, "address": live.url, "labels": labels,
                "current": [end - live.window, end], "baseline": [baseline - live.window, baseline],
                "signal": signal, "metrics": checks, "sources": list(old_sources.values()), "metric_targets": layered,
                "metric_routes": routes.snapshot,
                "recovery_coverage": {"ready": sum(row["required"] and row["state"] == "ready" for row in checks),
                                      "total": len(scope.recovery)}}


def coverage(binding, service, job, labels, directory, window, offset, anchor, domains, metric):
    def auxiliary(item):
        key, kind = item
        profile = binding.get("connectors", {}).get(kind)
        try:
            connector = host_for(profile, directory, kind) if profile else None
            read = optional_read(key, job, live.anchor - live.window, live.anchor, binding=connector)
        except ValueError as error:
            return {"source": kind, "state": "unavailable", "detail": str(error), "samples": None}
        return {"source": kind, "state": "unavailable" if read.state == "failed" else read.state,
                "samples": read.samples, "detail": read.detail}

    host = host_for(binding.get("host"), directory)
    live = live_for(host, window, offset or None, job, anchor=anchor)
    try:
        scope = scope_for(service, host, labels, {}) if service else None
        signal = signal_coverage(live, metric, labels)
        checks = [] if signal["state"] in UNREADABLE_SIGNAL else (
            metric_coverage(live, job, labels, domains, scope))
        configured = [(key, kind) for key, kind in CONNECTORS.items() if
                      kind in binding.get("connectors", {}) or (not service and configured_source(key))]
        with ThreadPoolExecutor(max_workers=3) as pool:
            sources = list(pool.map(auxiliary, configured))
        return {"checked_at": time(), "job": job, "address": host.url(), "labels": labels,
                "current": [live.anchor - live.window, live.anchor],
                "baseline": [live.anchor - live.offset - live.window, live.anchor - live.offset],
                "signal": signal, "metrics": checks, "sources": sources}
    finally:
        live.close()
