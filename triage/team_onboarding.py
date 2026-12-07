"""Keep an operator's measured setup separate from historical checks and test alerts."""

import json
from hashlib import sha256
from time import time
from uuid import uuid4

from .pilot import AlertInvestigation
from .pilot_metrics import metric_fingerprints, resolve_bound_sources


FIELDS = ("id", "started_at", "scope", "receiver", "revision", "signature", "coverage_at", "event", "viewed_at", "finished_at")
CHECK_FIELDS = ("bound_at", "coverage_check")
ONBOARDING_TARGET_SECONDS = 900


def intake_signature(scope):
    policy = scope.alert_investigation or AlertInvestigation()
    return json.dumps([scope.revision(), policy.window, policy.baseline_offset])


def intake_source_revision(snapshot):
    metrics = metric_fingerprints(snapshot)
    return sha256(json.dumps(metrics, sort_keys=True).encode()).hexdigest() if metrics else None


def current_intake_source_revision(scope):
    _, snapshot = resolve_bound_sources(scope.metric_bindings())
    return intake_source_revision(snapshot)


def intake_source_issue(check, current_revision):
    revision = intake_source_revision((check or {}).get("metric_routes"))
    if not revision:
        return "missing_provenance"
    return "source_changed" if revision != current_revision else None


def create_onboarding_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS team_onboarding (id TEXT PRIMARY KEY, operator TEXT NOT NULL, started_at REAL NOT NULL, "
               "scope TEXT, receiver TEXT, revision TEXT, signature TEXT, coverage_at REAL, event TEXT, viewed_at REAL, "
               "finished_at REAL, superseded_at REAL, bound_at REAL, coverage_check TEXT, coverage_snapshot TEXT)")
    columns = {row[1] for row in db.execute("PRAGMA table_info(team_onboarding)")}
    for name, datatype in (("bound_at", "REAL"), ("coverage_check", "TEXT"), ("coverage_snapshot", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE team_onboarding ADD COLUMN {name} {datatype}")
    db.execute("CREATE INDEX IF NOT EXISTS team_onboarding_operator ON team_onboarding(operator)")
    db.execute("CREATE INDEX IF NOT EXISTS team_onboarding_scope_started ON team_onboarding(scope,started_at)")


def current_onboarding(db, subject):
    fields = (*FIELDS, *CHECK_FIELDS)
    row = db.execute(f"SELECT {','.join(fields)} FROM team_onboarding WHERE operator=? AND superseded_at IS NULL "
                     "ORDER BY rowid DESC LIMIT 1", (subject,)).fetchone()
    if not row:
        return None
    record = dict(zip(fields, row))
    if record["coverage_check"] is not None:
        record["coverage_check"] = json.loads(record["coverage_check"])
    return record


def next_formal_alert(db, record, scope_revision, revisions):
    if record["finished_at"] is not None or record["event"] is not None:
        return None
    row = db.execute("SELECT id,created FROM team_event WHERE scope=? AND receiver=? AND created>=? "
                     "AND alert_key IS NOT NULL AND json_extract(data,'$.alert_intake_revision') IN (SELECT value FROM json_each(?)) "
                     "AND json_extract(data,'$.scope_revision')=? "
                     "ORDER BY created DESC,id DESC LIMIT 1",
                     (record["scope"], record["receiver"], record["started_at"], json.dumps(revisions), scope_revision)).fetchone()
    return {"id": row[0], "received_at": row[1]} if row else None


def start_onboarding(db, subject, restart):
    previous = current_onboarding(db, subject)
    now = time()
    if previous and previous["finished_at"] is None:
        if not restart:
            return previous
        db.execute("UPDATE team_onboarding SET superseded_at=? WHERE id=?", (now, previous["id"]))
    db.execute("INSERT INTO team_onboarding(id,operator,started_at) VALUES (?,?,?)", (uuid4().hex, subject, now))
    return current_onboarding(db, subject)


def bind_onboarding(db, subject, attempt, scope, receiver, revisions, signature, *, only_unbound=False):
    current = current_onboarding(db, subject)
    if not current or current["id"] != attempt or current["finished_at"] is not None:
        raise ValueError("当前接入记录已变化，请刷新后继续。")
    same_binding = ((current["scope"], current["receiver"], current["signature"]) == (scope, receiver, signature)
                    and current["revision"] in revisions)
    if not same_binding:
        if only_unbound and current["scope"]:
            raise ValueError("本轮已有服务绑定，请核对当前进度后再决定是否切换。")
        db.execute("UPDATE team_onboarding SET scope=?,receiver=?,revision=?,signature=?,bound_at=?,"
                   "coverage_at=NULL,coverage_check=NULL,coverage_snapshot=NULL,event=NULL,viewed_at=NULL WHERE id=?",
                   (scope, receiver, revisions[0], signature, time(), attempt))
    return current_onboarding(db, subject)


def finish_onboarding(db, current, *, coverage_check=None, event=None, viewed=None, coverage_current=True):
    coverage = current["coverage_at"] if coverage_current else None
    if coverage_check is not None:
        passed = coverage_check["total"] > 0 and coverage_check["ready"] == coverage_check["total"]
        coverage = coverage_check["checked_at"] if passed else None
    else:
        coverage_check = current["coverage_check"]
    event, viewed = (event, viewed) if event else (current["event"], current["viewed_at"])
    finished = max(coverage, viewed) if coverage is not None and viewed is not None else None
    saved_check = json.dumps(coverage_check) if coverage_check is not None else None
    db.execute("UPDATE team_onboarding SET coverage_at=?,coverage_check=?,event=?,viewed_at=?,finished_at=? WHERE id=?",
               (coverage, saved_check, event, viewed, finished, current["id"]))


def check_belongs_to_attempt(current, scope, signature, receiver_revisions, checked_from, previous):
    return bool(current and current["finished_at"] is None and current["scope"] == scope
                and current["signature"] == signature and current["revision"] in receiver_revisions.get(current["receiver"], ())
                and checked_from >= (current["bound_at"] or current["started_at"])
                and (not previous or previous.get("_onboarding_record") == current["id"]))


def saved_intake_check(db, scope, signature, *, attempt=None):
    if attempt:
        row = db.execute("SELECT coverage_snapshot FROM team_onboarding WHERE id=?", (attempt["id"],)).fetchone()
        if row and row[0]:
            return json.loads(row[0])
    row = db.execute("SELECT data FROM team_intake_coverage WHERE scope=? AND signature=?", (scope, signature)).fetchone()
    shared = json.loads(row[0]) if row else None
    if attempt:
        # Older installations kept an attempt's last readings in the shared entry.
        summary = attempt["coverage_check"]
        if (not shared or not summary or shared.get("_onboarding_record") != attempt["id"]
                or shared["checked_at"] != summary["checked_at"]):
            return None
    return shared


def note_data_check(db, current, result, document):
    coverage = result["recovery_coverage"]
    check = {key: result[key] for key in ("checked_at", "checked_from_at")}
    check.update(ready=coverage["ready"], total=coverage["total"])
    finish_onboarding(db, current, coverage_check=check)
    db.execute("UPDATE team_onboarding SET coverage_snapshot=? WHERE id=?", (document, current["id"]))


def note_formal_view(db, current, item, revisions, scope, now):
    event_revision = item.get("alert_intake_revision")
    if (not current or current["finished_at"] is not None or current["event"] or event_revision not in revisions
            or current["revision"] not in revisions or item["created"] < current["started_at"]
            or item.get("scope_revision") != scope.revision()
            or (current["scope"], current["receiver"], current["signature"]) != (item["scope"], item["receiver"], intake_signature(scope))):
        return False
    coverage_current = True
    if current["coverage_at"] is not None:
        check = saved_intake_check(db, scope.id, current["signature"], attempt=current)
        coverage_current = intake_source_issue(check, current_intake_source_revision(scope)) is None
    finish_onboarding(db, current, event=item["id"], viewed=now, coverage_current=coverage_current)
    if current["revision"] != event_revision:
        db.execute("UPDATE team_onboarding SET revision=? WHERE id=?", (event_revision, current["id"]))
    return True
