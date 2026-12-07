"""One alert routing policy for live intake and read-only onboarding checks."""

import json
from hashlib import sha256
from itertools import combinations
from math import isfinite

from .desk_setup import at, mapped
from .desk_sources import ALERTS, normalize

SCOPE_KEYS = {"environment": ("env", "environment"), "cluster": ("cluster",), "namespace": ("namespace",)}


def native_batch(receiver, envelope):
    if not isinstance(envelope, dict):
        raise ValueError("告警请求体须是 JSON 对象。")
    grouped = receiver.provider in ("grafana", "alertmanager", "vmalert") and receiver.mapping is None
    if grouped and (not isinstance(envelope.get("alerts"), list) or not 1 <= len(envelope["alerts"]) <= 100):
        raise ValueError("告警请求体须包含 1–100 条原生通知。")
    truncated = envelope.get("truncatedAlerts", 0) if grouped else 0
    if type(truncated) is not int or not 0 <= truncated <= 9_007_199_254_740_991:
        raise ValueError("源端截断数量须是非负整数。")
    if receiver.mapping is not None:
        mapping = receiver.mapping
        events = at(envelope, mapping.events) if mapping.events else envelope
        if isinstance(events, list) and len(events) > 100:
            raise ValueError("每批告警最多 100 条，请调整发送端分组。")
        rows = mapped(envelope, mapping, routing_label_keys(receiver))
        for row in rows:
            row["labels"] = {key: value for key, value in row["labels"].items() if value is not None}
    else:
        if isinstance(envelope.get("alerts"), list) and len(envelope["alerts"]) > 100:
            raise ValueError("每批告警最多 100 条，请调整发送端分组。")
        method = ALERTS[receiver.provider][2]
        rows = normalize("webhook" if method == "template" else receiver.provider, envelope)
    if not rows:
        raise ValueError("未识别此平台的告警通知，请检查发送模板或字段映射。")
    return rows, truncated


def alert_identity(receiver, alert):
    labels = json.dumps(alert["labels"], sort_keys=True)
    fingerprint = alert.get("fingerprint") or labels
    key = sha256(json.dumps([receiver.id, str(fingerprint), alert["start"]]).encode()).hexdigest()
    return key, sha256(labels.encode()).hexdigest()


def matches_previous_label_projection(receiver, alert, signature, old_keys, current_keys):
    if receiver.mapping is None or not signature or not alert.get("fingerprint") or not set(old_keys) < set(current_keys):
        return False
    # Mapped notifications only parsed the routing keys configured at intake.
    previous_labels = {key: value for key, value in alert["labels"].items() if key in old_keys or key == "alertname"}
    return sha256(json.dumps(previous_labels, sort_keys=True).encode()).hexdigest() == signature


def alert_status(alert, now):
    if str(alert["labels"].get("opsdesk_test", "")).lower() == "true":
        return "test"
    start = alert["start"]
    if start is None or not isfinite(start) or start <= 0 or start > now + 60 or alert["status"] not in ("firing", "resolved"):
        return "invalid"
    return alert["status"]


def resolved_time(alert, now):
    end = alert["end"]
    return end if end is not None and isfinite(end) and alert["start"] <= end <= now + 60 else now


def routing_label_keys(receiver):
    keys = {key for route in receiver.routes for key in route.labels}
    keys.update(key for dimension in SCOPE_KEYS for key in scope_label_keys(receiver, dimension))
    return keys


def routing_labels(receiver, labels):
    keys = routing_label_keys(receiver)
    return {key: labels[key] if isinstance(labels[key], str) and len(labels[key]) <= 200 else None
            for key in keys if key in labels}


def scope_label_keys(receiver, dimension):
    custom = receiver.scope_labels.get(dimension)
    return (*SCOPE_KEYS[dimension], custom) if custom and custom not in SCOPE_KEYS[dimension] else SCOPE_KEYS[dimension]


def scope_conflict(receiver, labels, scope):
    return any(labels[key] != expected for dimension, expected in zip(SCOPE_KEYS, scope.split("/")[1:])
               for key in scope_label_keys(receiver, dimension) if key in labels)


def manual_targets(receiver, labels):
    candidates = receiver.matching_scopes(labels) or {route.scope for route in receiver.routes}
    return {target for target in candidates if not scope_conflict(receiver, labels, target)}


def closest_route_issues(receiver, labels, scope):
    choices = []
    for route in receiver.routes:
        if route.scope != scope:
            continue
        expected = dict(route.labels)
        for dimension, value in zip(SCOPE_KEYS, scope.split("/")[1:]):
            custom = receiver.scope_labels.get(dimension)
            aliases = scope_label_keys(receiver, dimension)
            present = [key for key in aliases if key in labels]
            if custom:
                expected.setdefault(custom, value)
            elif dimension == "environment" and not present and not any(key in expected for key in aliases):
                expected["environment"] = value
            for key in present:
                expected.setdefault(key, value)
        issues = []
        for label, value in sorted(expected.items()):
            if label not in labels:
                issues.append({"label": label, "state": "missing"})
            elif labels[label] is None or not labels[label].strip():
                issues.append({"label": label, "state": "invalid"})
            elif labels[label] != value:
                issues.append({"label": label, "state": "different"})
        choices.append(issues)
    return min(choices, key=len, default=[])


def route_configuration_digest(receiver, routes):
    filters = sorted((route.scope, sorted(route.labels.items())) for route in routes)
    config = {"scope_labels": receiver.scope_labels, "routes": filters}
    if receiver.mapping is not None:
        config["mapping"] = receiver.mapping.model_dump(mode="json")
    return sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def routing_revision(receiver):
    return route_configuration_digest(receiver, receiver.approved_routes or receiver.routes)


def routing_versions(receiver, scope):
    versions = [routing_revision(receiver)]
    if receiver.approved_routes:
        # Older versions hashed the active routes in enrollment order. A proof for this scope
        # could only have been written after its route was activated.
        first = next((index for index, route in enumerate(receiver.routes, 1) if route.scope == scope), None)
        if first is None:
            return ()
        versions.extend(route_configuration_digest(receiver, receiver.routes[:end])
                        for end in range(first, len(receiver.routes) + 1))
    return tuple(dict.fromkeys(versions))


def delivery_digest(receiver, routing):
    return sha256(json.dumps([receiver.provider, receiver.token_env, routing]).encode()).hexdigest()


def delivery_revision(receiver):
    return delivery_digest(receiver, routing_revision(receiver))


def delivery_versions(receiver, scope):
    return tuple(delivery_digest(receiver, revision) for revision in routing_versions(receiver, scope))


def label_capture_revision(receiver):
    return delivery_digest(receiver, route_configuration_digest(receiver, receiver.routes))


def label_parser_revision(receiver):
    mapping = receiver.mapping.model_dump(mode="json") if receiver.mapping is not None else None
    return sha256(json.dumps([receiver.provider, mapping], sort_keys=True).encode()).hexdigest()


def route_saved_alert(receiver, item):
    if item.get("label_match_revision") != label_capture_revision(receiver):
        captured = item.get("label_match_keys") or ()
        if item.get("label_parser_revision") != label_parser_revision(receiver) or routing_label_keys(receiver) - set(captured):
            return None
    return route_alert(receiver, item["label_match"])


def route_alert(receiver, labels):
    candidates = receiver.matching_scopes(labels)
    if len(candidates) != 1:
        if candidates:
            return "ambiguous", None
        scope_keys = set(receiver.scope_labels.values()).union(*SCOPE_KEYS.values())
        mismatches = [{key for key, value in route.labels.items() if labels.get(key) != value}
                      for route in receiver.routes]
        if any(keys <= scope_keys and keys.isdisjoint(labels) for keys in mismatches):
            return "scope_missing", None
        if any(keys <= scope_keys for keys in mismatches):
            return "scope_conflict", None
        return "unmatched", None
    scope, = candidates
    if scope_conflict(receiver, labels, scope):
        return "scope_conflict", None
    for dimension in SCOPE_KEYS:
        custom = receiver.scope_labels.get(dimension)
        present = any(key in labels for key in scope_label_keys(receiver, dimension))
        if (custom and custom not in labels) or (dimension == "environment" and not present):
            return "scope_missing", None
    return "matched", scope


def count_route_overlaps(receiver):
    return sum(first.scope != second.scope and
               all(second.labels.get(key, value) == value for key, value in first.labels.items())
               for first, second in combinations(receiver.routes, 2))
