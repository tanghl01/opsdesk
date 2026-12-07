"""Read and merge immutable, service-scoped evidence references for an event."""

import json

from .instances import show, span
from .ops_catalog import PROBES
from .ops_sources import EVIDENCE_WINDOWS, INSTANCE_RECOVERY_LIMIT, OPTIONAL, instance_read_complete, retryable
from .auxiliary_evidence import context_label


def archive_attempt(item, identifier, reason, now, draft_evidence=None):
    snapshots = ("anchor", "window", "baseline_offset", "result_id", "verification_id", "verification_anchor", "recovery_status",
                 "flow_ids", "state", "changed_at", "message", "last_retry")
    entry = {key: item.get(key) for key in snapshots}
    entry["verification_samples"] = item.get("verification_samples") if not item.get("verification_id") else None
    return {**entry, "attempt_id": identifier, "reason": reason, "archived_at": now, "archived_evidence": draft_evidence}


def disposition_plan(db, item, result_id, section):
    if result_id != item.get("result_id") and not any(
            attempt.get("result_id") == result_id for attempt in item.get("history", ())):
        return None
    saved = db.execute("SELECT result FROM runs WHERE id=?", (result_id,)).fetchone()
    report = json.loads(saved[0]) if saved else {}
    if report.get("pilot_scope") != item["scope"]:
        return None
    plan = report.get("operator_plan") or {}
    step = plan.get(section)
    if not step or not step.get("title") or not step.get("action"):
        return None
    return {"result_id": result_id, "section": section, "title": step["title"], "action": step["action"],
            "prerequisite": step.get("prerequisite"), "evidence": step.get("evidence", []), "context": step.get("context", []),
            "recovery_checks": [{key: value for key, value in row.items() if key in (
                "probe", "title", "unit", "lower", "upper", "minimum_samples", "minimum_comparable_samples", "per_instance")}
                                for row in plan.get("recovery_checks", ())]}


def lookup_retry(db, item, evidence_id):
    checkpoint_id = item.get("checkpoint")
    if checkpoint_id:
        checkpoint = db.execute("SELECT revision,context,state FROM inquiry_checkpoint WHERE id=?", (checkpoint_id,)).fetchone()
        if checkpoint is not None:
            revision, context, state = checkpoint
            context, state = json.loads(context), json.loads(state)
            details = {"kind": "checkpoint", "ref": checkpoint_id, "revision": revision}
            return retry_input(item, evidence_id, details, context, state)
    if item.get("result_id"):
        record = db.execute("SELECT result FROM runs WHERE id=?", (item["result_id"],)).fetchone()
        if record:
            result = json.loads(record[0])
            details = {"kind": "report", "ref": item["result_id"]}
            return retry_input(item, evidence_id, details, result, result)
    raise ValueError("本轮没有已保存的取证步骤，请先发起或继续调查。")


def retry_input(item, identifier, meta, context, state):
    if context.get("pilot_scope") != item["scope"] or context.get("catalog_revision") != item["scope_revision"]:
        raise ValueError("取证记录对应的服务配置已变化。")
    original = next((row for row in state["evidence"] if row["id"] == identifier), None)
    if not original or not retry_candidate(original, item["scope"]):
        raise ValueError("请选择当前调查中读取失败或缺数据的证据。")
    return meta, context, state, original


def retry_candidate(row, scope):
    return (row["source"] == scope and bool(row.get("query"))
            and row.get("probe") in PROBES.keys() | OPTIONAL.keys() and retryable(row))


def merge_instance_read(original, fresh, *, samples=False):
    field, statuses, query = ("instance_samples", "instance_sample_status", "instance_sample_query") if samples else (
        "instances", "instance_read_status", "instance_query")
    filled = {key for key in EVIDENCE_WINDOWS if not instance_read_complete(original, key, samples=samples)
              and fresh.get(statuses, {}).get(key) == "ready"}
    if not filled:
        return {}, filled
    readings = {item["instance"]: {**item, **dict.fromkeys(filled)} for item in original.get(field, ())}
    for item in fresh[field]:
        target = readings.setdefault(item["instance"], {"instance": item["instance"], **dict.fromkeys(EVIDENCE_WINDOWS)})
        target.update({key: item.get(key) for key in filled})
    ranking = sorted((item for item in readings.values() if any(item.get(key) is not None for key in EVIDENCE_WINDOWS)),
                     key=lambda item: (-(item["current"] or 0), item["instance"]))
    policy = "instance_sample_status" in fresh or "instance_sample_status" in original
    cap = INSTANCE_RECOVERY_LIMIT if policy else 12
    state = {key: "ready" if key in filled or instance_read_complete(original, key, samples=samples)
             else original.get(statuses, {}).get(key, "not_read") for key in EVIDENCE_WINDOWS}
    if policy and len(ranking) > cap:
        state = dict.fromkeys(EVIDENCE_WINDOWS, "incomplete")
    return {field: ranking[:cap], query: fresh[query], statuses: state}, filled


def merge_row(original, fresh):
    filled = {key for key in EVIDENCE_WINDOWS if original.get(key) is None and fresh.get(key) is not None}
    instances, instance_filled = merge_instance_read(original, fresh)
    counts, sample_filled = merge_instance_read(original, fresh, samples=True)
    if not (filled or instance_filled or sample_filled):
        return original
    merged = {**original, **{key: fresh[key] for key in filled}, **instances, **counts}
    if "metric_target" in fresh:
        merged.setdefault("metric_target", fresh["metric_target"])
    status = original.get("read_status") or {key: "ready" if original[key] is not None else "empty"
                                             for key in EVIDENCE_WINDOWS}
    merged["read_status"] = {**status, **{key: "ready" for key in filled}}
    windows = {"baseline": "基线", "current": "故障窗"}
    completed = [prefix + windows[key] for names, prefix in ((filled, ""), (instance_filled, "实例"), (sample_filled, "实例样本"))
                 for key in EVIDENCE_WINDOWS if key in names]
    merged["detail"] = (f"{span(merged['start'], merged['end'])} · 基线 {show(merged['baseline'])} → "
                        f"当前 {show(merged['current'])} {merged['unit']} · 单项重试补齐{'、'.join(completed)}")
    if "current" in filled and fresh.get("diagnostic_context") is not None:
        merged["diagnostic_context"] = fresh["diagnostic_context"]
        labels = context_label(merged["diagnostic_context"])
        if labels:
            merged["detail"] += " · " + labels
    return merged
