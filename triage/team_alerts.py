"""Store the individual monitor notifications that belong to a team event."""

import json
from hashlib import sha256
from math import ceil

from .prometheus import duration_seconds
from .redaction import redact
from .team_routing import delivery_revision, delivery_versions, resolved_time

INSTANCE_DISPLAY_LIMIT = 20


def create_members(db):
    db.execute("CREATE TABLE IF NOT EXISTS team_alert_member ("
               "key TEXT PRIMARY KEY, event TEXT NOT NULL, group_key TEXT, signature TEXT NOT NULL, "
               "target TEXT, phase TEXT NOT NULL, started REAL NOT NULL, resolved REAL, last_seen REAL NOT NULL, "
               "firing_count INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS team_alert_member_group ON team_alert_member(group_key, phase)")
    db.execute("CREATE INDEX IF NOT EXISTS team_alert_member_event ON team_alert_member(event, phase, target)")


def verification_outdated(item):
    return bool(not item.get("archived") and item.get("alert_episode_changed_at") and item.get("verification_anchor")
                and item["verification_anchor"] - duration_seconds(item["window"]) < item["alert_episode_changed_at"])


def investigation_episode_advanced(item):
    change = item.get("alert_episode_changed_at")
    if not change or item.get("archived") or item["state"] == "closed":
        return False
    observed = item.get("investigation_episode_at")
    if observed is None:
        observed = item["anchor"] if item.get("result_id") or item.get("checkpoint") else change
    return change > observed


def investigation_outdated(item):
    change = item.get("alert_episode_changed_at")
    if not change or item.get("archived") or item["state"] == "closed":
        return False
    first, latest = alert_window_bounds(item)
    return investigation_episode_advanced(item) or not all(fault_window_covers(item, value) for value in (first, latest))


def fault_window_covers(item, timestamp):
    return item["anchor"] - duration_seconds(item["window"]) <= timestamp <= item["anchor"]


def alert_window_bounds(item):
    latest = max(item["alert_started_at"], item.get("alert_latest_joined_started_at", item["alert_episode_changed_at"]))
    first = item.get("alert_first_started_at", item["alert_started_at"])
    if latest - first > duration_seconds(item["window"]):
        first = latest
    return first, latest


def latest_alert_window_end(item):
    _, latest_start = alert_window_bounds(item)
    return ceil(latest_start * 1000) / 1000


def latest_alert_anchor(item, readable_end):
    first, latest = alert_window_bounds(item)
    if fault_window_covers(item, first) and fault_window_covers(item, latest) and item["anchor"] <= readable_end:
        return item["anchor"]
    window = duration_seconds(item["window"])
    preferred_end = min(first + window, latest_alert_window_end(item) + window / 2)
    return min(readable_end, preferred_end)


def _scoped_group_key(receiver_id, revision, scope_id, scope_revision, labels_identity):
    identity = [receiver_id, revision, scope_id, scope_revision, labels_identity]
    return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def scoped_group_key(receiver, scope, signature):
    if scope and signature:
        return _scoped_group_key(receiver.id, delivery_revision(receiver), scope.id, scope.revision(), [signature])
    return None


def membership(receiver, alert):
    labels = alert["labels"]
    instance = labels.get("instance")
    target = redact(str(instance))[:200] if isinstance(instance, str) and instance.strip() else None
    grouped = (target and target == instance and isinstance(labels.get("alertname"), str)
               and labels["alertname"].strip() and not receiver.mapping
               and receiver.provider in ("grafana", "alertmanager", "vmalert"))
    if not grouped:
        return target, None, None
    # Hash every other label so distinct endpoints, severities and environments stay separate.
    group_labels = {key: value for key, value in labels.items() if key != "instance"}
    signature = sha256(json.dumps(group_labels, sort_keys=True).encode()).hexdigest()
    return target, signature, group_labels


def compatible_group_keys(receiver, scope, signature, group_labels):
    scope_revision = scope.revision()
    return [_scoped_group_key(receiver.id, revision, scope.id, scope_revision, labels)
            for revision in delivery_versions(receiver, scope.id) for labels in ([signature], group_labels)]


def active_event(db, groups, target, start, window):
    rows = db.execute("SELECT DISTINCT event.id,event.data FROM team_event AS event "
                      "JOIN team_alert_member AS member ON member.event=event.id "
                      "WHERE member.group_key IN (SELECT value FROM json_each(?)) AND member.phase='firing' AND event.state<>'closed' "
                      "AND json_extract(event.data,'$.alert_started_at') BETWEEN ? AND ? LIMIT 2",
                      (json.dumps(groups), start - window, start + window)).fetchall()
    if len(rows) != 1:
        return None
    identifier, data = rows[0]
    repeated_instance = db.execute("SELECT 1 FROM team_alert_member WHERE event=? AND target=? AND phase='firing'",
                                   (identifier, target)).fetchone()
    return None if repeated_instance else json.loads(data)


def member_activity(db, identifier):
    rows = db.execute(
        "SELECT target,MAX(phase='firing') AS active,MIN(started),MAX(started),MAX(last_seen),MAX(resolved),SUM(firing_count) "
        "FROM team_alert_member WHERE event=? AND target IS NOT NULL GROUP BY target ORDER BY active DESC,target LIMIT ?",
        (identifier, INSTANCE_DISPLAY_LIMIT + 1)).fetchall()
    items = [{"name": name, "active": bool(active), "first_started_at": first, "last_started_at": last_start,
              "last_seen_at": last_seen, "last_resolved_at": resolved, "firing_count": count}
             for name, active, first, last_start, last_seen, resolved, count in rows[:INSTANCE_DISPLAY_LIMIT]]
    return items, len(rows) > INSTANCE_DISPLAY_LIMIT


def record_member(db, *, key, item, group, signature, target, alert, phase, now, legacy=False):
    before = item.get("alert_status")
    resolved = resolved_time(alert, now) if phase == "resolved" else None
    member_phase = "resolved" if legacy and before == "resolved" else phase
    if legacy and before == "resolved":
        resolved = item.get("alert_resolved_at") or resolved
    count = int(phase == "firing") + int(legacy and before == "firing")
    db.execute("INSERT INTO team_alert_member VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
               "group_key=COALESCE(group_key,excluded.group_key), "
               "last_seen=excluded.last_seen, firing_count=firing_count+excluded.firing_count, "
               "phase=CASE WHEN excluded.phase='resolved' THEN 'resolved' ELSE phase END, "
               "resolved=COALESCE(resolved,excluded.resolved)",
               (key, item["id"], group, signature, target, member_phase, alert["start"], resolved, now, count))
    first, count, active, last_end = db.execute(
        "SELECT MIN(started),SUM(firing_count),SUM(phase='firing'),MAX(resolved) "
        "FROM team_alert_member WHERE event=?", (item["id"],)).fetchone()
    instances, truncated = member_activity(db, item["id"])
    item.update(alert_status="firing" if active else "resolved", alert_resolved_at=None if active else last_end,
                alert_first_started_at=first, alert_last_seen_at=now, alert_firing_count=count,
                alert_instances=[{"name": row["name"], "active": row["active"]} for row in instances],
                alert_instances_truncated=truncated)
    return before != item["alert_status"]
