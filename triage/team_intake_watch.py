"""Correlate a short-lived test delivery with one authorized setup session."""

import json
import re
from contextlib import closing
from time import time
from uuid import uuid4

from .team_routing import alert_status, delivery_revision, delivery_versions, native_batch, route_alert, routing_labels

WATCH_SECONDS = 600
WATCH_RESULT_SECONDS = 1800
WATCH_ATTEMPT_LIMIT = 8
WATCH_ID = re.compile(r"[a-f0-9]{32}")


def create_watch_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS team_intake_watch (id TEXT PRIMARY KEY, scope TEXT NOT NULL, "
               "receiver TEXT NOT NULL, operator TEXT NOT NULL, revision TEXT NOT NULL, started REAL NOT NULL, "
               "expires REAL NOT NULL, state TEXT NOT NULL, seen REAL, matched INTEGER NOT NULL, "
               "UNIQUE(scope,receiver,operator))")
    db.execute("CREATE INDEX IF NOT EXISTS team_intake_watch_expiry ON team_intake_watch(expires)")
    db.execute("CREATE TABLE IF NOT EXISTS team_intake_attempt (seq INTEGER PRIMARY KEY, watch TEXT NOT NULL, "
               "at REAL NOT NULL, state TEXT NOT NULL, matched INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS team_intake_attempt_watch ON team_intake_attempt(watch,seq DESC)")


def public_watch(row, now, attempts=()):
    keys = ("id", "receiver", "revision", "started_at", "expires_at", "status", "last_seen_at", "matched")
    values = dict(zip(keys, row))
    return {**values, "active": values["expires_at"] > now, "attempts": list(attempts)}


def start_watch(store, scope, receiver, identity):
    now = time()
    expires = min(now + WATCH_SECONDS, identity.expires_at)
    if expires <= now:
        raise PermissionError("登录已过期，请重新连接公司账号。")
    identifier, revision = uuid4().hex, delivery_revision(receiver)
    with store.write(immediate=True) as db:
        oldest = now - WATCH_RESULT_SECONDS
        db.execute("DELETE FROM team_intake_attempt WHERE watch IN "
                   "(SELECT id FROM team_intake_watch WHERE expires<=? OR (scope=? AND receiver=? AND operator=?))",
                   (oldest, scope.id, receiver.id, identity.subject))
        db.execute("DELETE FROM team_intake_watch WHERE expires<=?", (oldest,))
        db.execute("INSERT INTO team_intake_watch VALUES (?,?,?,?,?,?,?,'waiting',NULL,0) "
                   "ON CONFLICT(scope,receiver,operator) DO UPDATE SET id=excluded.id,revision=excluded.revision,"
                   "started=excluded.started,expires=excluded.expires,state='waiting',seen=NULL,matched=0",
                   (identifier, scope.id, receiver.id, identity.subject, revision, now, expires))
    return public_watch((identifier, receiver.id, revision, now, expires, "waiting", None, 0), now)


def watches_for(db, scope, identity):
    now = time()
    rows = db.execute(
        "SELECT w.id,w.receiver,w.revision,w.started,w.expires,w.state,w.seen,w.matched, "
        "(SELECT json_group_array(json_object('at',at,'status',state,'matched',matched)) "
        " FROM (SELECT at,state,matched FROM team_intake_attempt WHERE watch=w.id ORDER BY seq DESC LIMIT ?)) "
        "FROM team_intake_watch AS w WHERE w.scope=? AND w.operator=? AND w.expires>?",
        (WATCH_ATTEMPT_LIMIT, scope.id, identity.subject, now - WATCH_RESULT_SECONDS))
    return {row[1]: public_watch(row[:8], now, json.loads(row[8])) for row in rows}


def lookup_watch(store, receiver, identifier):
    if not receiver or not WATCH_ID.fullmatch(identifier):
        return None
    with closing(store.connect()) as db:
        row = db.execute("SELECT scope,revision FROM team_intake_watch WHERE id=? AND receiver=? AND expires>?",
                         (identifier, receiver.id, time())).fetchone()
    if not row or not any(route.scope == row[0] for route in receiver.routes) or row[1] not in delivery_versions(receiver, row[0]):
        return None
    return {"id": identifier, "scope": row[0], "receiver": receiver.id, "revision": row[1]}


def record_watch(store, watch, state, matched=0):
    now = time()
    with store.write(immediate=True) as db:
        updated = db.execute(
            "UPDATE team_intake_watch SET state=?,seen=?,matched=? WHERE id=? AND revision=? AND expires>? "
            "AND (state<>? OR matched<>? OR seen<?)",
            (state, now, matched, watch["id"], watch["revision"], now, state, matched, now - 2))
        if updated.rowcount:
            db.execute("INSERT INTO team_intake_attempt(watch,at,state,matched) VALUES (?,?,?,?)",
                       (watch["id"], now, state, matched))
            db.execute("DELETE FROM team_intake_attempt WHERE watch=? AND seq < "
                       "(SELECT min(seq) FROM (SELECT seq FROM team_intake_attempt WHERE watch=? ORDER BY seq DESC LIMIT ?))",
                       (watch["id"], watch["id"], WATCH_ATTEMPT_LIMIT))
            if state == "matched":
                db.execute("INSERT INTO team_alert_delivery(scope,receiver,kind,revision,at) VALUES (?,?,'test',?,?) "
                           "ON CONFLICT(scope,receiver,kind) DO UPDATE SET revision=excluded.revision,at=excluded.at",
                           (watch["scope"], watch["receiver"], watch["revision"], now))
        return bool(updated.rowcount or db.execute("SELECT 1 FROM team_intake_watch WHERE id=? AND expires>?",
                                                   (watch["id"], now)).fetchone())


def observe_payload(receiver, watch, envelope):
    try:
        alerts, truncated = native_batch(receiver, envelope)
    except ValueError:
        return "invalid_envelope", 0
    if truncated:
        return "source_truncated", 0
    now = time()
    if any(alert_status(alert, now) != "test" for alert in alerts):
        return "test_marker_missing", 0
    matched, error = 0, None
    for alert in alerts:
        outcome, target = route_alert(receiver, routing_labels(receiver, alert["labels"]))
        if outcome == "matched" and target == watch["scope"]:
            matched += 1
        elif not error:
            error = "other_service" if outcome == "matched" else outcome
    return error or "matched", matched
