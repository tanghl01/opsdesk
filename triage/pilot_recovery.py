"""Build and evaluate a recovery contract from the service policy."""

from decimal import Decimal
from math import ceil, isfinite

from .instances import show
from .ops_catalog import INSTANCE_METRICS, PROBES, expression, metric_query
from .ops_sources import INSTANCE_RECOVERY_LIMIT

INSTANCE_EVIDENCE_FIELDS = ("instances", "instance_query", "instance_read_status",
                            "instance_samples", "instance_sample_query", "instance_sample_status")


def instance_snapshot(row, window):
    result = {}
    complete = True
    for field, status, upper in (("instances", "instance_read_status", 100), ("instance_samples", "instance_sample_status", None)):
        values = {}
        for item in row.get(field, ()):
            name, value = item.get("instance"), item.get(window)
            if value is None:
                continue
            if (not isinstance(name, str) or not name.strip() or name in values or type(value) not in (int, float)
                    or not isfinite(value) or value < 0 or (upper is not None and value > upper)):
                complete = False
                continue
            values[name] = value
        result[field] = values
        complete &= bool(values) and len(values) <= INSTANCE_RECOVERY_LIMIT and row.get(status, {}).get(window) == "ready"
    result["complete"] = complete
    return result


def contract_for(scope, rows):
    observed = {row["probe"]: row for row in rows if row["source"] == scope.id}
    checks = []
    for rule in scope.recovery:
        row = observed.get(rule.probe, {})
        policy = rule.model_dump(exclude={"per_instance"})
        if rule.min_traffic_ratio is None:
            del policy["min_traffic_ratio"]
        check = {"id": f"V:{rule.probe}", "job": scope.id, **policy,
                 "baseline": row.get("baseline"), "incident": row.get("current"),
                 "baseline_samples": observed.get(rule.sample_probe, {}).get("baseline")}
        if rule.per_instance:
            check["instance_basis"] = {key: instance_snapshot(row, window)
                                       for key, window in (("baseline", "baseline"), ("incident", "current"))}
        checks.append(check)
    return checks


def check_instance_queries(scope, row, window):
    target = scope.resolved_metric_probes().get(row["probe"], "default")
    labels = scope.metric_bindings()[target].labels
    for key, probe in zip(("instance_query", "instance_sample_query"), INSTANCE_METRICS[row["probe"]]):
        status_key = "instance_read_status" if key == "instance_query" else "instance_sample_status"
        ran = any(state in ("ready", "incomplete") for state in row.get(status_key, {}).values())
        if (ran or row.get(key) is not None) and row.get(key) != expression(probe, scope.id, window, labels=labels):
            raise ValueError("实例证据的查询与服务范围或时间窗不一致。")


def check_metric_query(row, scope_id, targets, bindings, window, *, require_target):
    probe = row["probe"]
    name = targets.get(probe, "default")
    binding = bindings[name]
    labels = binding.labels
    native = getattr(binding, "native", None)
    target = row.get("metric_target")
    if ((target is None and require_target) or (target is not None and (
            not isinstance(target, dict) or target.get("id") != name or target.get("labels") != labels))):
        raise ValueError("复测证据的指标目标与服务目录不一致。")
    if native and (not target or any(target.get(key) != value for key, value in native.target().items())):
        raise ValueError("复测证据的原生指标目标与服务目录不一致。")
    # A directory file can legitimately reorder matchers without changing the scope.
    expected_query = metric_query(probe, scope_id, window, labels=target["labels"] if target is not None else labels,
                                  native=native)
    if row.get("query") != expected_query:
        language = native.query_label if native else "PromQL"
        raise ValueError(f"复测证据的 {language} 与服务范围或时间窗不一致。")


def checked_contract(scope, prior):
    if any(key not in prior for key in ("anchor", "window_seconds", "baseline_offset_seconds")):
        raise ValueError("原调查缺少基线或故障时段，请重新调查。")
    baseline = prior["anchor"] - prior["baseline_offset_seconds"]
    window = prior["window_seconds"]
    rows = prior.get("evidence", [])
    required = set(scope.required_probes())
    instance_probes = {rule.probe for rule in scope.recovery if rule.per_instance}
    targets, bindings = scope.resolved_metric_probes(), scope.metric_bindings()
    seen = set()
    for row in rows:
        probe = row.get("probe")
        if probe not in required:
            continue
        if (probe in seen or row.get("source") != scope.id or row.get("end") != prior["anchor"]
                or row.get("start") != prior["anchor"] - window or row.get("baseline_end") != baseline
                or row.get("baseline_start") != baseline - window):
            raise ValueError("原调查的必验指标与服务或时间窗不一致，请重新调查。")
        seen.add(probe)
        check_metric_query(row, scope.id, targets, bindings, window, require_target=bool(prior.get("metric_routes")))
        if probe in instance_probes:
            check_instance_queries(scope, row, window)
    expected = contract_for(scope, rows)
    if prior.get("ops_recovery") != expected:
        raise ValueError("原调查缺少当前策略要求的完整恢复条件，请重新调查。")
    return expected


def thresholds(rule, row, limits):
    _, lower, upper = limits(row)
    return (lower if rule["min_value"] is None else rule["min_value"],
            upper if rule["max_value"] is None else rule["max_value"])


def traffic_sample_floor(rule, baseline_samples):
    ratio = rule.get("min_traffic_ratio")
    if ratio is None or baseline_samples is None:
        return None
    return max(rule["min_samples"], ceil(Decimal(str(baseline_samples)) * Decimal(str(ratio))))


def recovery_preview(contract, evidence, limits):
    observed = {(row["source"], row["probe"]): row["id"] for row in evidence}
    checks = []
    for rule in contract:
        key, baseline, count = rule["probe"], rule["baseline"], rule["baseline_samples"]
        probe = PROBES[key]
        lower, upper = thresholds(rule, {"probe": key, "baseline": baseline, "current": baseline}, limits)
        if baseline is None or count is None:
            baseline_state = "missing"
        elif count < rule["min_samples"]:
            baseline_state = "low_samples"
        elif lower is None and upper is None:
            baseline_state = "missing_threshold"
        else:
            baseline_state = "ready"
        checks.append({"probe": key, "title": probe.title, "unit": probe.unit, "lower": lower, "upper": upper,
                       "baseline": baseline, "incident": rule["incident"], "baseline_samples": count,
                       "minimum_samples": rule["min_samples"], "baseline_state": baseline_state,
                       "evidence_id": observed.get((rule["job"], key)),
                       "sample_evidence_id": observed.get((rule["job"], rule["sample_probe"]))})
        if "min_traffic_ratio" in rule:
            checks[-1].update(min_traffic_ratio=rule["min_traffic_ratio"],
                              minimum_comparable_samples=traffic_sample_floor(rule, count))
        if "instance_basis" in rule:
            checks[-1]["per_instance"] = True
    return checks


def outside_limits(value, lower, upper):
    return (lower is not None and value < lower) or (upper is not None and value > upper)


def recovery_followup(report, contract):
    """Identify which window needs more evidence without changing stored verdicts."""
    history, shortfalls, thresholds_missing = [], [], []
    by_id = {rule["id"]: rule for rule in contract}
    for row in report.get("evidence", []):
        title = row["title"]
        minimum = row.get("minimum_samples")
        if minimum is None or row.get("passed") is True:
            continue
        aggregate_pending = row.get("aggregate_passed", row.get("passed")) is None
        if aggregate_pending:
            if row.get("baseline") is None or row.get("baseline_samples") is None or row["baseline_samples"] < minimum:
                history.append(title + "（基线）")
            count = row.get("samples")
            floor = row.get("minimum_comparable_samples") or minimum
            if count is not None and count < floor:
                shortfalls.append({"title": title, "samples": count, "minimum": floor})
            if row.get("baseline") is not None and row.get("lower") is None and row.get("upper") is None:
                thresholds_missing.append(title)
        basis = by_id.get(row["id"], {}).get("instance_basis", {})
        if any(not window.get("complete") for window in basis.values()):
            history.append(title + "（原调查实例覆盖不足）")
        for instance in (row.get("instance_recovery") or {}).get("items", []):
            if instance["passed"] is not None:
                continue
            name = title + " · " + instance["instance"]
            missing = []
            if instance["baseline"] is None or (instance["baseline_samples"] or 0) < minimum:
                missing.append("基线")
            if instance["incident"] is None or (instance["incident_samples"] or 0) < minimum:
                missing.append("故障窗")
            if missing:
                history.append(name + "（" + "、".join(missing) + "）")
            floor = instance.get("minimum_comparable_samples") or minimum
            if instance["samples"] is not None and instance["samples"] < floor:
                shortfalls.append({"title": name, "samples": instance["samples"], "minimum": floor})
            if instance["baseline"] is not None and instance["lower"] is None and instance["upper"] is None:
                thresholds_missing.append(name)
    next_window_end = None
    if shortfalls and report.get("anchor") is not None and report.get("window_seconds"):
        next_window_end = report["anchor"] + report["window_seconds"]
    return {"history": history, "shortfalls": shortfalls, "thresholds": thresholds_missing,
            "next_window_end": next_window_end}


def assess(row, lower, upper, rule):
    if (row["current"] is not None and row["samples"] is not None and row["samples"] >= row["minimum_samples"]
            and outside_limits(row["current"], rule["min_value"], rule["max_value"])):
        return False, "复测值超出服务约定阈值"
    if any(row[key] is None for key in ("baseline", "current", "samples", "baseline_samples")):
        return None, "基线、复测值或样本量缺失"
    if min(row["samples"], row["baseline_samples"]) < row["minimum_samples"]:
        return None, "基线或复测样本不足"
    if lower is None and upper is None:
        return None, "缺少可比较的验收阈值"
    if outside_limits(row["current"], lower, upper):
        return False, "指标已超限"
    floor = row.get("minimum_comparable_samples")
    if floor is not None and row["samples"] < floor:
        return None, f"复测流量不足，{show(row['baseline_samples'])} 个基线请求需要至少 {floor} 个复测请求"
    return True, "样本充足"


def instance_verdict(rule, row, limits):
    base, fault = (rule["instance_basis"][key] for key in ("baseline", "incident"))
    after = instance_snapshot(row, "current")
    active = set()
    for observed in (base, fault, after):
        active.update(observed["instances"])
        active.update(name for name, count in observed["instance_samples"].items() if count > 0)
    readings = []
    for name in sorted(active):
        result = {"instance": name, "probe": rule["probe"], "baseline": base["instances"].get(name),
                  "incident": fault["instances"].get(name), "current": after["instances"].get(name),
                  "minimum_samples": rule["min_samples"], "baseline_samples": base["instance_samples"].get(name),
                  "incident_samples": fault["instance_samples"].get(name), "samples": after["instance_samples"].get(name)}
        if "min_traffic_ratio" in rule:
            result["minimum_comparable_samples"] = traffic_sample_floor(rule, result["baseline_samples"])
        lower, upper = thresholds(rule, result, limits)
        passed, quality = assess(result, lower, upper, rule)
        if passed is None and result["current"] is None:
            quality = "复测窗未返回此实例的指标"
        elif passed is True and (result["incident"] is None or (result["incident_samples"] or 0) < rule["min_samples"]):
            passed, quality = None, "故障窗实例读数或样本量不足"
        readings.append({**result, "passed": passed, "lower": lower, "upper": upper, "quality": quality})
    complete = all(window["complete"] for window in (base, fault, after))
    statuses = {item["passed"] for item in readings}
    passed = False if False in statuses else True if complete and statuses == {True} else None
    return {"passed": passed, "complete": complete, "items": readings}


def combined_verdict(aggregate, instances):
    if aggregate is False or instances is False:
        return False
    return True if aggregate is True and instances is True else None


def reading_proof(row):
    fields = ("id", "source", "probe", "title", "query", "metric_target", "current", "read_status",
              "start", "end", "baseline_start", "baseline_end")
    return {key: row[key] for key in fields if key in row}


def historical_sample_fields(contract, prior_rows):
    observed = {(row["source"], row["probe"]): row for row in prior_rows}
    history = {}
    for rule in contract:
        source = observed.get((rule["job"], rule["sample_probe"]))
        proof = {**reading_proof(source), "baseline": source.get("baseline")} if source else None
        history[rule["id"]] = {"incident_samples": source.get("current") if source else None,
                               "prior_sample_evidence": proof}
    return history


def check_historical_samples(row, expected):
    # Older reports reference the original investigation without copying its sample query.
    if any(key in row for key in expected) and any(key not in row or row[key] != value for key, value in expected.items()):
        raise ValueError("故障窗样本量或查询与原调查不一致。")


def span_rows(contract, sampled, limits, *, prior_rows=None):
    observed = {row["probe"]: row for row in sampled}
    history = historical_sample_fields(contract, prior_rows) if prior_rows is not None else {}
    records = []
    for rule in contract:
        row = dict(observed[rule["probe"]])
        sample = observed[rule["sample_probe"]]
        row.update(id=rule["id"], baseline=rule["baseline"], incident=rule["incident"], samples=sample["current"],
                   sample_evidence=reading_proof(sample),
                   minimum_samples=rule["min_samples"], baseline_samples=rule["baseline_samples"])
        row.update(history.get(rule["id"], {}))
        if sample.get("query"):
            language = {"zabbix": "Zabbix 历史查询", "cloudwatch": "CloudWatch 指标查询"}.get(
                (sample.get("metric_target") or {}).get("provider"), "PromQL")
            row["queries"] = {**row.get("queries", {}), f"复测样本量 {language}": sample["query"]}
        if "min_traffic_ratio" in rule:
            row["minimum_comparable_samples"] = traffic_sample_floor(rule, row["baseline_samples"])
        lower, upper = thresholds(rule, row, limits)
        passed, quality = assess(row, lower, upper, rule)
        row.update(passed=passed, lower=lower, upper=upper, quality=quality)
        if "instance_basis" in rule:
            instances = instance_verdict(rule, row, limits)
            row.update(aggregate_passed=passed, instance_recovery=instances, passed=combined_verdict(passed, instances["passed"]))
        records.append(row)
    return records


def confirm_recovery(scope, prior, report, changed_at, limits, *, saved_samples=None):
    if not prior or not report or changed_at is None:
        raise ValueError("缺少调查、处置或复测证据，暂不能关闭。")
    if (prior.get("pilot_scope") != scope.id or prior.get("catalog_revision") != scope.revision()
            or report.get("pilot_scope") != scope.id or report.get("catalog_revision") != scope.revision()
            or report.get("recovery_of") != prior.get("id") or report.get("recovery_status") != "recovered"):
        raise ValueError("复测未对应当前事件及策略，请重新调查及复测后再关闭。")
    if prior.get("metric_routes") and report.get("metric_routes") != prior["metric_routes"]:
        raise ValueError("复测使用的指标目标与原调查不同，暂不能关闭。")
    contract = checked_contract(scope, prior)
    window = prior["window_seconds"]
    end = report.get("anchor")
    rows = report.get("evidence", [])
    if end is None or report.get("window_seconds") != window or end - window < max(changed_at, prior["anchor"]):
        raise ValueError("复测尚未覆盖处置后的完整窗口，暂不能关闭。")
    if len(rows) != len(contract) or {row["id"] for row in rows} != {rule["id"] for rule in contract}:
        raise ValueError("复测缺少一项或多项必验指标，暂不能关闭。")
    baseline = prior["anchor"] - prior["baseline_offset_seconds"]
    by_id = {row["id"]: row for row in rows}
    targets, bindings = scope.resolved_metric_probes(), scope.metric_bindings()
    require_target = bool(report.get("metric_routes"))
    samples = saved_samples or {}
    history = historical_sample_fields(contract, prior.get("evidence", ()))
    for rule in contract:
        row = by_id[rule["id"]]
        check_historical_samples(row, history[rule["id"]])
        if (row.get("source") != scope.id or row.get("probe") != rule["probe"] or row.get("start") != end - window
                or row.get("end") != end or row.get("baseline_end") != baseline or row.get("baseline_start") != baseline - window
                or row.get("baseline") != rule["baseline"] or row.get("incident") != rule["incident"]
                or row.get("baseline_samples") != rule["baseline_samples"] or row.get("minimum_samples") != rule["min_samples"]):
            raise ValueError("复测证据与原调查的范围、时间窗或策略不一致，暂不能关闭。")
        lower, upper = thresholds(rule, row, limits)
        if row.get("minimum_comparable_samples") != traffic_sample_floor(rule, rule["baseline_samples"]):
            raise ValueError("复测流量门槛与原基线不一致，暂不能关闭。")
        if ((row.get("lower"), row.get("upper")) != (lower, upper) or row.get("passed") is not True
                or assess(row, lower, upper, rule)[0] is not True):
            raise ValueError("必验项仍未达标或样本量不足，暂不能关闭。")
        check_metric_query(row, scope.id, targets, bindings, window, require_target=require_target)
        raw = samples.get(rule["id"])
        if raw is not None and any(raw.get(key) != row.get(key) for key in ("source", "probe", "end", "current", "query", "metric_target")):
            raise ValueError("复测指标与原始读数不一致，暂不能关闭。")
        sample_id = f"V:{rule['sample_probe']}"
        stored_sample = samples.get(sample_id)
        sample_proof = row.get("sample_evidence")
        if sample_proof is None and stored_sample is not None:
            # Legacy runs kept the sample query in the event's saved progress.
            sample_proof = reading_proof(stored_sample)
        if not isinstance(sample_proof, dict):
            raise ValueError("缺少复测样本量的查询记录，请重新复测。")
        if (sample_proof.get("id") != sample_id or sample_proof.get("probe") != rule["sample_probe"]
                or sample_proof.get("source") != scope.id or sample_proof.get("start") != end - window
                or sample_proof.get("end") != end or sample_proof.get("baseline_start") != baseline - window
                or sample_proof.get("baseline_end") != baseline or sample_proof.get("current") != row["samples"]
                or (stored_sample is not None and sample_proof != reading_proof(stored_sample))):
            raise ValueError("复测样本量与原始读数、服务范围或时间窗不一致，暂不能关闭。")
        check_metric_query(sample_proof, scope.id, targets, bindings, window, require_target=require_target)
        if "instance_basis" in rule:
            check_instance_queries(scope, row, window)
            if raw is not None and any(raw.get(key) != row.get(key) for key in INSTANCE_EVIDENCE_FIELDS):
                raise ValueError("逐实例复测结果与保存的原始读数不一致，暂不能关闭。")
            instances = instance_verdict(rule, row, limits)
            if row.get("instance_recovery") != instances or instances["passed"] is not True:
                raise ValueError("实例复测仍未达标或证据不足，暂不能关闭。")


def recovery_detail(row):
    labels = {True: "达标", False: "超限", None: "待核实"}
    label = labels[row.get("aggregate_passed", row["passed"])]
    limit = " / ".join(text for bound, text in ((row["lower"], f"下限 {show(row['lower'])}"),
                                               (row["upper"], f"上限 {show(row['upper'])}"))
                       if bound is not None) or "缺阈值"
    detail = (f"{label} · {row['title']} · 基线 {show(row['baseline'])} → 故障窗 {show(row['incident'])} → "
              f"复测 {show(row['current'])} {row['unit']} · {limit}")
    if "samples" in row:
        minimum = row.get("minimum_comparable_samples") or row["minimum_samples"]
        samples = [row["baseline_samples"], row.get("incident_samples"), row["samples"]]
        detail += (f" · 基线/故障/复测样本 {' / '.join(show(count) for count in samples)}"
                   f"（复测至少 {minimum}） · {row['quality']}")
    if row.get("instance_recovery"):
        breakdown = row["instance_recovery"]
        detail += f" · 逐实例{labels[breakdown['passed']]}"
        for item in breakdown["items"]:
            if item["passed"] is not True:
                detail += f" · {item['instance']} {show(item['current'])} {row['unit']} {labels[item['passed']]}"
                if item["passed"] is None:
                    detail += f"（{item['quality']}）"
    return detail
