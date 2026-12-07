"""Authenticated team events, durable alert intake, and scoped investigation jobs."""

import json
import logging
import math
import os
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from sqlite3 import OperationalError
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, perf_counter, time
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .desk_coverage import team_coverage
from .desk_setup import GUIDES, cloudwatch_sample, sample
from .desk_sources import ALERTS, alert_topic
from .flow_progress import FlowPaused
from .ops_catalog import PROBES
from .ops_sources import OPTIONAL, PROBE_TITLES
from .ops_workflow import hypotheses, measurements, refresh_ops_report
from .pilot import AlertInvestigation, Config, Identity, load_catalog
from .pilot_metrics import RecordedSourcesChanged, report_metric_source_issue, require_report_metric_sources
from .pilot_recovery import checked_contract, confirm_recovery, historical_sample_fields, instance_snapshot, recovery_followup
from .pilot_session import MetricSourcesUnavailable, PilotRequest, WORKERS, resolve_request, retry_pilot_probe, run_pilot
from .prometheus import duration_seconds
from .redaction import redact
from .session import requested_time
from .team_alerts import (active_event, compatible_group_keys, create_members, investigation_episode_advanced,
                          investigation_outdated, latest_alert_anchor, latest_alert_window_end, member_activity, membership,
                          record_member, scoped_group_key, verification_outdated)
from .team_evidence import archive_attempt, disposition_plan, lookup_retry, merge_row, retry_candidate
from .team_enrollment import authorized_profiles, create_enrollment_router
from .team_experience import ConfirmExperience, WithdrawExperience, change_experience, current_experience, experience_history
from .team_intake_watch import create_watch_table, lookup_watch, observe_payload, record_watch, start_watch, watches_for
from .team_knowledge import TeamKnowledge, create_team_knowledge_router
from .team_metrics import ALERT_ACK, ALERT_OUTCOMES, FIRST_EVIDENCE, TEAM_SCOPE_WORKERS, UI_EVIDENCE_DISPLAY, scoped_operations
from .team_onboarding import (ONBOARDING_TARGET_SECONDS, bind_onboarding, check_belongs_to_attempt, create_onboarding_table,
                              current_intake_source_revision, current_onboarding, intake_signature, intake_source_issue,
                              next_formal_alert, note_data_check, note_formal_view,
                              saved_intake_check, start_onboarding)
from .team_replay_export import EXPORT_LAYERS, ReplayExport, capture_replay
from .team_routing import (SCOPE_KEYS, alert_identity, alert_status, closest_route_issues, count_route_overlaps, delivery_revision,
                           delivery_versions, label_capture_revision, label_parser_revision, manual_targets,
                           matches_previous_label_projection, native_batch, resolved_time, route_alert, route_saved_alert,
                           routing_label_keys, routing_labels, routing_revision, routing_versions,
                           scope_conflict, scope_label_keys)
from .team_trial import TrialFeedback, current_feedback, feedback_allowed, save_feedback, scoped_trial_activity

LOGGER = logging.getLogger(__name__)
LEASE_SECONDS = 12
LEASE_HEARTBEAT_SECONDS = 2
MAX_LEASE_RECOVERIES = 2
TERMINAL = {"complete", "failed", "paused", "human"}
PAUSABLE = {"queued", "running", "verify_queued", "verifying", "retry_queued", "retrying", "pausing"}
SHIFT_ACTIONS = {"claim_incident", "offer_handoff", "accept_handoff", "take_incident"}
REPLAYABLE_EVENT_ACTIONS = {"note", "verify", "retry_verification", "close"}
TASK_NAMES = {"verify_queued": "verify", "verifying": "verify", "retry_queued": "retry", "retrying": "retry"}
TASK_ACCESS_MESSAGES = {
    "catalog_unavailable": "暂时无法读取服务目录，请联系工作台管理员核对配置。",
    "scope_changed": "服务范围或验收配置已变化，暂无法沿用原取证范围。",
    "session_expired": "发起任务时使用的登录已过期，已保存取证进度。",
    "operator_denied": "事件操作权限已失效，暂无法取证。",
    "alert_route_changed": "告警路由或自动调查配置已变化，暂无法按原授权取证。",
}
RESET_VERIFICATION = {"verification_id": None, "recovery_status": None, "verification_run": None,
                      "verification_anchor": None, "verification_samples": None, "resume_work": None}
COVERAGE_WORKERS = BoundedSemaphore(2)
REPLAY_EXPORT_WORKERS = BoundedSemaphore(1)
RENDER_RECEIPT_MAX_AGE = 600
PROGRESS_WATCH_SECONDS = 6
AUDIT_PAGE_SIZE = 50
TEAM_QUEUE_READY = {"idle", "dispatching", "busy"}
TEAM_QUEUE_STALL_SECONDS = 12
TEAM_QUEUE_SHUTDOWN_SECONDS = 12


class QueueProgress:
    def __init__(self):
        self.observation = ("starting", monotonic())

    def record(self, state):
        self.observation = (state, monotonic())

    def status(self):
        state, last_pass = self.observation
        return "stalled" if monotonic() - last_pass > TEAM_QUEUE_STALL_SECONDS else state


def team_queue_status(app):
    managed = getattr(app.state, "team_queue", None)
    if not managed:
        return "not_running"
    thread, progress = managed
    return progress.status() if thread.is_alive() else "not_running"


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def paused_state(item):
    return "human" if item.get("handoff") else "paused"


def resume_requires_latest_window(item):
    return (investigation_episode_advanced(item) or
            ((item.get("task_issue") or {}).get("reason") == "alert_window_changed" and investigation_outdated(item)))


def usable_metric(row):
    value = row.get("current")
    return (bool(row.get("query")) and row["probe"] not in ("logs", "traces", "changes")
            and type(value) in (int, float) and math.isfinite(value))


def usable_metric_event(event):
    return event["operation"] == "read_ops_signal" and any(map(usable_metric, event.get("records", ())))


def observe_first_evidence(item):
    source = item["source"] if item["source"] in ALERTS else "manual"
    FIRST_EVIDENCE.labels(source).observe(max(0, item["first_evidence_at"] - item["created"]))


def service_summary(scope):
    _, environment, cluster, namespace = scope.id.split("/")
    return {"id": scope.id, "name": scope.name, "environment": environment, "cluster": cluster,
            "namespace": namespace, "owner": scope.owner_team}


def receiver_for(catalog, identifier):
    return next((receiver for receiver in catalog.alert_receivers if receiver.id == identifier), None)


def reviewable_receivers(catalog, identity):
    if identity.expires_at <= time():
        return []
    return [receiver for receiver in catalog.alert_receivers if identity.groups & receiver.review_groups]


def identity_access_key(identity):
    return sha256(json.dumps([identity.subject, sorted(identity.groups)]).encode()).hexdigest()


def check_session_identity(access_key, identity):
    if access_key is not None and not compare_digest(access_key.encode(), identity_access_key(identity).encode()):
        raise HTTPException(409, "公司登录身份已变化，请核对当前账号后再操作。",
                            headers={"X-OpsDesk-Session-Changed": "1"})


def scope_for(catalog, identifier):
    return next((scope for scope in catalog.services if scope.id == identifier), None)


def can_check_receiver(scope, receiver, identity):
    return bool(receiver and identity.groups & receiver.review_groups and any(route.scope == scope.id for route in receiver.routes))


def task_access_issue(item, catalog):
    if catalog is None:
        return "catalog_unavailable"
    scope = scope_for(catalog, item["scope"])
    if not scope or scope.revision() != item["scope_revision"]:
        return "scope_changed"
    actor = item.get("actor")
    if actor:
        if actor["expires_at"] <= time():
            return "session_expired"
        if not scope.can_operate(Identity(actor["subject"], frozenset(actor["groups"]), actor["expires_at"])):
            return "operator_denied"
        if not (item.get("assignment_dispatch") and item["state"] == "running"):
            return None
    receiver = receiver_for(catalog, item.get("receiver"))
    if item.get("assignment_dispatch") and item["state"] == "running":
        if not (receiver and actor and frozenset(actor["groups"]) & receiver.review_groups
                and item["assignment_dispatch"] in routing_versions(receiver, scope.id)
                and item["scope"] in manual_targets(receiver, item["label_match"])):
            return "alert_route_changed"
        if (item.get("assignment_route_revision") and
                item["assignment_route_revision"] not in delivery_versions(receiver, scope.id)):
            return "alert_route_changed"
    elif not actor and not (receiver and receiver.auto_investigate
                            and route_alert(receiver, item["label_match"]) == ("matched", item["scope"])):
        return "alert_route_changed"
    return None


class ManualEvent(Config):
    service: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=600)
    at: str | None = None
    window: str | None = None
    baseline_offset: str | None = None
    submission_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class RoutePreview(Config):
    envelope: str = Field(min_length=1, max_length=256_000)


class IntakeWatch(Config):
    service: str = Field(min_length=1, max_length=200)
    receiver: str = Field(min_length=1, max_length=100)


class OnboardingRequest(Config):
    action: Literal["start", "restart", "bind"]
    attempt: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    service: str | None = Field(default=None, min_length=1, max_length=200)
    receiver: str | None = Field(default=None, min_length=1, max_length=100)
    only_unbound: bool = False


class CoverageRequest(Config):
    service: str = Field(min_length=1, max_length=200)
    window: str | None = Field(default=None, max_length=8)
    baseline_offset: str | None = Field(default=None, max_length=8)
    at: str | None = Field(default=None, max_length=50)
    onboarding: bool = False
    retry_failed: bool = False
    retry_probe: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    retry_source: Literal["loki", "tempo", "grafana"] | None = None
    retry_target: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.-]{1,48}$")
    retry_checked_at: float | None = Field(default=None, gt=0)


class PlanReference(Config):
    result_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    section: Literal["primary", "follow_up"]


class EventAction(Config):
    action: Literal["note", "pause", "takeover", "resume", "verify", "close", "rescope", "retry_probe",
                    "retry_verification", "reinvestigate", "latest_alert_window", "continue_evidence", "discard_continuation",
                    "claim_incident", "offer_handoff", "accept_handoff", "take_incident"]
    note: str = Field(default="", max_length=500)
    changed_at: str | None = None
    plan_reference: PlanReference | None = None
    at: str | None = None
    window: str | None = None
    baseline_offset: str | None = None
    evidence_id: str | None = Field(default=None, pattern=r"^O:\d{1,6}$")
    verification_id: str | None = Field(default=None, min_length=1, max_length=100)
    verification_probe: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,100}$")
    recovery_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    focus: str = Field(default="", max_length=160)
    shift_revision: int | None = Field(default=None, strict=True, ge=0)
    submission_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


def submission_fingerprint(payload, **normalized):
    content = {**payload.model_dump(mode="json", exclude={"submission_id"}), **normalized}
    if content.get("action") == "note":
        content.pop("recovery_revision", None)
    return sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def prior_submission(db, key, fingerprint, event=None):
    row = db.execute("SELECT event, fingerprint FROM team_submission WHERE actor=? AND operation=? AND id=?", key).fetchone()
    if row is None:
        return None
    if row[1] != fingerprint or (event is not None and row[0] != event):
        raise HTTPException(409, "此提交编号已用于另一份内容，请核对后重新提交。")
    return row[0]


def record_submission(db, key, event, fingerprint):
    db.execute("INSERT INTO team_submission (actor, operation, id, event, fingerprint) VALUES (?, ?, ?, ?, ?)",
               (*key, event, fingerprint))


def recovery_revision(item):
    fields = ("id", "result_id", "changed_at", "disposition_revision", "verification_id", "verification_run",
              "alert_episode_changed_at")
    return sha256(json.dumps([item.get(key) for key in fields]).encode()).hexdigest()


SHIFT_CONTEXT_FIELDS = {
    "alert": ("alert_episode_changed_at", "alert_resolved_at"),
    "investigation": ("anchor", "result_id"),
    "disposition": ("changed_at",),
    "verification": ("verification_anchor", "verification_id"),
    "state": ("state",),
}


def shift_context(item):
    return {key: item.get(key) for keys in SHIFT_CONTEXT_FIELDS.values() for key in keys}


def shift_details(item, identity):
    shift = dict(item.get("shift_assignment", {}))
    offered = shift.pop("offered_context", None)
    changes = []
    if offered and shift.get("offer_status") != "withdrawn":
        changes = [name for name, fields in SHIFT_CONTEXT_FIELDS.items()
                   if any(offered.get(key) != item.get(key) for key in fields)]
    return {**shift, "revision": shift.get("revision", 0), "is_mine": shift.get("owner") == identity.subject,
            "offered_state": offered["state"] if offered else None, "changes_since_offer": changes}


def change_shift(item, payload, identity):
    shift = shift_details(item, identity)
    if payload.shift_revision != shift["revision"]:
        raise HTTPException(409, "交接记录已更新，请刷新后按当前跟进人操作。")
    action = payload.action
    current = item.get("shift_assignment", {})
    now = time()
    context = shift_context(item)
    if action == "claim_incident" and not shift.get("owner"):
        updated = {"owner": identity.subject, "claimed_at": now}
    elif action == "take_incident" and shift.get("owner") and not shift["is_mine"] and not shift.get("pending"):
        reason = redact(payload.note).strip()
        if not reason:
            raise ValueError("请填写直接接手的原因。")
        takeover = {"previous_owner": shift["owner"], "owner": identity.subject, "at": now, "reason": reason}
        updated = {**current, "owner": identity.subject, "claimed_at": now, "takeover": takeover}
    elif action == "offer_handoff" and shift["is_mine"] and not shift.get("pending"):
        note = redact(payload.note).strip()
        if not note:
            raise ValueError("请填写接班人需要继续处理的事项。")
        updated = {**current, "offered_by": identity.subject, "offered_at": now, "note": note, "pending": True,
                   "offer_status": "pending", "offered_context": context}
    elif action == "accept_handoff" and shift.get("pending"):
        updated = {**current, "pending": False}
        if shift["is_mine"]:
            action = "withdraw_handoff"
            updated["offer_status"] = "withdrawn"
        else:
            updated.update(owner=identity.subject, claimed_at=now, offer_status="accepted")
    else:
        raise HTTPException(409, "当前事件已有跟进人，或已没有可接手的交接。")
    item["shift_assignment"] = {**updated, "revision": shift["revision"] + 1}
    if action == "take_incident":
        return action, updated["takeover"]
    details = {"previous_owner": current.get("owner"), "owner": updated.get("owner"), "context": context}
    if action in ("accept_handoff", "withdraw_handoff"):
        details.update(offered_at=current.get("offered_at"), offered_context=current.get("offered_context"),
                       changes_since_offer=shift["changes_since_offer"])
    return action, details


class AlertAssignment(Config):
    service: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=500)
    route_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class RenderReceipt(Config):
    sequences: list[Annotated[int, Field(strict=True, gt=0, le=9_007_199_254_740_991)]] = Field(min_length=1, max_length=128)
    watch_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ProgressWatch(Config):
    watch_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    visible: bool = Field(strict=True)


class LostLease(Exception):
    pass


class AlertWindowChanged(FlowPaused):
    pass


class TeamDesk:
    def __init__(self, store):
        self.store = store
        self.knowledge = TeamKnowledge(store)
        with closing(store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS team_event (id TEXT PRIMARY KEY, alert_key TEXT UNIQUE, "
                       "scope TEXT, receiver TEXT, state TEXT NOT NULL, created REAL NOT NULL, "
                       "lease TEXT, lease_until REAL, data TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_jobs ON team_event(state, created)")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_lease ON team_event(lease_until) WHERE lease_until IS NOT NULL")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_scope ON team_event(scope, created DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_unassigned ON team_event(created DESC,id DESC) WHERE scope IS NULL")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_receiver_unassigned ON team_event(receiver,created DESC,id DESC) "
                       "WHERE scope IS NULL AND state='pending'")
            db.execute("CREATE TABLE IF NOT EXISTS team_event_audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "event TEXT NOT NULL, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, details TEXT)")
            if not any(column[1] == "details" for column in db.execute("PRAGMA table_info(team_event_audit)")):
                db.execute("ALTER TABLE team_event_audit ADD COLUMN details TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS team_event_audit_lookup ON team_event_audit(event, seq)")
            db.execute("CREATE TABLE IF NOT EXISTS team_submission (actor TEXT NOT NULL, operation TEXT NOT NULL, "
                       "id TEXT NOT NULL, event TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(actor, operation, id))")
            db.execute("CREATE TABLE IF NOT EXISTS team_receiver_receipt (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS team_receiver_rejection (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS team_alert_delivery (scope TEXT NOT NULL, receiver TEXT NOT NULL, "
                       "kind TEXT NOT NULL, revision TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(scope,receiver,kind))")
            db.execute("CREATE TABLE IF NOT EXISTS team_alert_delivery_event (scope TEXT NOT NULL, receiver TEXT NOT NULL, "
                       "revision TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL, PRIMARY KEY(scope,receiver))")
            if any(row[1] == "event" for row in db.execute("PRAGMA table_info(team_alert_delivery)")):
                db.execute("INSERT OR REPLACE INTO team_alert_delivery_event SELECT scope,receiver,revision,at,event "
                           "FROM team_alert_delivery WHERE kind='live' AND event IS NOT NULL")
                db.execute("ALTER TABLE team_alert_delivery DROP COLUMN event")
            create_members(db)
            create_watch_table(db)
            create_onboarding_table(db)
            db.execute("CREATE TABLE IF NOT EXISTS team_intake_coverage (scope TEXT PRIMARY KEY, signature TEXT NOT NULL,"
                       " anchor REAL NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS team_render_receipt (evidence_seq INTEGER PRIMARY KEY, received_at REAL NOT NULL, "
                       "delay_seconds REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS team_render_expected (evidence_seq INTEGER PRIMARY KEY, written_at REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS team_render_expected_window ON team_render_expected(written_at)")
            db.execute("CREATE TABLE IF NOT EXISTS team_progress_watch (event TEXT NOT NULL, viewer TEXT NOT NULL, "
                       "watch_id TEXT NOT NULL, opened REAL NOT NULL, updated REAL NOT NULL, expires_at REAL, "
                       "PRIMARY KEY(event,viewer,watch_id))")
            db.execute("CREATE TABLE IF NOT EXISTS team_measurement_epoch (name TEXT PRIMARY KEY, started REAL NOT NULL)")
            db.executemany("INSERT OR IGNORE INTO team_measurement_epoch VALUES (?,?)",
                           ((name, time()) for name in ("first_evidence_coverage", "ui_evidence_coverage")))

    @staticmethod
    def audit(db, identifier, actor, action, *, details=None):
        db.execute("INSERT INTO team_event_audit(event,at,actor,action,details) VALUES (?,?,?,?,?)",
                   (identifier, time(), actor, action, json.dumps(details, ensure_ascii=False) if details is not None else None))

    @staticmethod
    def audit_page(db, identifier, before=None):
        args = (identifier,)
        where = "event=?"
        if before is not None:
            if not db.execute("SELECT 1 FROM team_event_audit WHERE event=? AND seq=?", (identifier, before)).fetchone():
                raise HTTPException(404, "操作记录的分页位置已失效，请返回最新记录。")
            where += " AND seq<?"
            args += (before,)
        rows = db.execute(f"SELECT seq,at,actor,action,details FROM team_event_audit WHERE {where} ORDER BY seq DESC LIMIT ?",
                          (*args, AUDIT_PAGE_SIZE + 1)).fetchall()
        items = [{"seq": seq, "at": at, "actor": actor, "action": action,
                  **({"details": json.loads(details)} if details else {})}
                 for seq, at, actor, action, details in rows[:AUDIT_PAGE_SIZE]]
        return {"items": items, "before": items[-1]["seq"] if len(rows) > AUDIT_PAGE_SIZE else None}

    def event_audit_page(self, identifier, catalog, identity, before):
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            self.get(db, identifier, catalog, identity)
            return self.audit_page(db, identifier, before)

    def event_probe_audit(self, identifier, catalog, identity, before, attempt_id):
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            item, _ = self.get(db, identifier, catalog, identity)
            attempt = item
            if attempt_id:
                attempt = next((entry for entry in item.get("history", ()) if entry["attempt_id"] == attempt_id), None)
                if not attempt:
                    raise HTTPException(404, "未找到该次取证。")
            predicate = "scope=? AND flow_id IN (SELECT value FROM json_each(?))"
            args = (item.get("scope"), json.dumps(attempt.get("flow_ids") or []))
            if before is not None:
                if not db.execute(f"SELECT 1 FROM tool_audit WHERE {predicate} AND seq=?", (*args, before)).fetchone():
                    raise HTTPException(404, "查询审计的分页位置已失效，请返回最新记录。")
                predicate += " AND seq<?"
                args += (before,)
            rows = db.execute("SELECT seq,at,actor,scope,probe,datasource,target_id,outcome,baseline_end,current_end,window_seconds,"
                              "baseline_outcome,current_outcome "
                              f"FROM tool_audit WHERE {predicate} ORDER BY seq DESC LIMIT ?", (*args, AUDIT_PAGE_SIZE + 1))
            columns = [field[0] for field in rows.description]
            page = [dict(zip(columns, row)) for row in rows.fetchall()]
        items = page[:AUDIT_PAGE_SIZE]
        for row in items:
            probe = row["probe"]
            row["title"] = PROBE_TITLES.get(probe, probe)
        return {"items": items, "before": items[-1]["seq"] if len(page) > AUDIT_PAGE_SIZE else None}

    @staticmethod
    def insert(db, item, key=None):
        if item["state"] == "queued":
            item.setdefault("evidence_requested_at", item["created"])
        cursor = db.execute("INSERT OR IGNORE INTO team_event(id,alert_key,scope,receiver,state,created,data) "
                            "VALUES (?,?,?,?,?,?,?)", (item["id"], key, item.get("scope"), item.get("receiver"),
                                                      item["state"], item["created"], json.dumps(item, ensure_ascii=False)))
        return bool(cursor.rowcount)

    @staticmethod
    def save(db, item, *, lease=None, keep_lease=False):
        if keep_lease:
            db.execute("UPDATE team_event SET state=?,data=? WHERE id=?",
                       (item["state"], json.dumps(item, ensure_ascii=False), item["id"]))
            return
        db.execute("UPDATE team_event SET state=?,data=?,lease=?,lease_until=? WHERE id=?",
                   (item["state"], json.dumps(item, ensure_ascii=False), lease,
                    time() + LEASE_SECONDS if lease else None, item["id"]))

    def receive(self, catalog, receiver, envelope):
        try:
            alerts, truncated = native_batch(receiver, envelope)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        receipt = {"received": len(alerts), "matched": 0, "pending": 0, "duplicate": 0, "grouped": 0,
                   "invalid": 0, "resolved": 0, "test": 0, "test_matched": 0, "truncated": truncated, "reasons": {}}

        def count_reason(reason):
            receipt["reasons"][reason] = receipt["reasons"].get(reason, 0) + 1

        service_by_id = {item.id: item for item in catalog.services}
        revision = delivery_revision(receiver)
        capture_revision = label_capture_revision(receiver)
        captured_keys = sorted(routing_label_keys(receiver))
        parser_revision = label_parser_revision(receiver)
        deliveries = {}
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = receipt["at"] = time()
            for alert in alerts:
                labels = alert["labels"]
                start, phase = alert["start"], alert_status(alert, now)
                if phase in ("test", "invalid"):
                    receipt[phase] += 1
                    count_reason(phase)
                    if phase == "test":
                        status, target = route_alert(receiver, routing_labels(receiver, labels))
                        if target in service_by_id:
                            deliveries[(target, "test")] = None
                            receipt["test_matched"] += 1
                        else:
                            count_reason(status)
                    continue
                match_labels = routing_labels(receiver, labels)
                key, signature = alert_identity(receiver, alert)
                binding_status, target = route_alert(receiver, match_labels)
                scope = service_by_id.get(target)
                policy = (scope.alert_investigation if scope else None) or AlertInvestigation()
                instance, group_signature, group_labels = membership(receiver, alert)
                group = scoped_group_key(receiver, scope, group_signature)
                member = db.execute("SELECT member.signature,member.phase,event.data FROM team_alert_member AS member "
                                    "JOIN team_event AS event ON event.id=member.event WHERE member.key=?", (key,)).fetchone()
                row = (member[2],) if member else db.execute(
                    "SELECT data FROM team_event WHERE alert_key=?", (key,)).fetchone()
                if row:
                    item = json.loads(row[0])
                    original = member[0] if member else item.get("label_signature")
                    previous_phase = member[1] if member else item.get("alert_status")
                    refresh_labels = (phase == "firing" and item["state"] == "pending" and not item["scope"]
                                      and item["alert_status"] == "firing" and item.get("label_parser_revision") == parser_revision
                                      and route_saved_alert(receiver, item) is None)
                    if original:
                        same_alert = original == signature or (refresh_labels and matches_previous_label_projection(
                            receiver, alert, original, item.get("label_match_keys") or (), captured_keys))
                    else:
                        saved = item["label_match"]
                        bound = item["scope"]
                        same_alert = (all(name in labels and labels[name] == value for name, value in saved.items())
                                      and (bool(saved) or not match_labels)
                                      and (not bound or not scope_conflict(receiver, match_labels, bound)))
                    if not same_alert:
                        receipt["invalid"] += 1
                        count_reason("resolution_conflict" if phase == "resolved" else "identity_conflict")
                        continue
                    matched_scope = bool(scope and item["scope"] == scope.id and item.get("scope_revision") == scope.revision())
                    versions = delivery_versions(receiver, scope.id) if matched_scope else ()
                    same_group_scope = group and (item.get("alert_intake_revision") in versions or
                                                  item.get("assignment_route_revision") in versions)
                    changed = record_member(db, key=key, item=item, group=group if same_group_scope else None,
                                            signature=signature, target=instance, alert=alert, phase=phase, now=now,
                                            legacy=member is None)
                    if refresh_labels and original:
                        item.update(label_match=match_labels, label_match_keys=captured_keys, label_match_revision=capture_revision,
                                    label_signature=signature)
                        if original != signature:
                            db.execute("UPDATE team_alert_member SET signature=? WHERE key=?", (signature, key))
                        self.audit(db, item["id"], "receiver:" + receiver.id, "alert_routing_labels_refreshed")
                    self.save(db, item, keep_lease=True)
                    if phase == "resolved" and previous_phase != "resolved":
                        if changed or previous_phase == "firing":
                            action = "alert_resolved" if changed else "alert_member_resolved"
                            self.audit(db, item["id"], "receiver:" + receiver.id, action,
                                       details={"instance": instance, "started_at": start, "resolved_at": resolved_time(alert, now)})
                        receipt["resolved"] += 1
                    else:
                        receipt["duplicate"] += 1
                        if previous_phase == "resolved":
                            count_reason("firing_after_resolution" if phase == "firing" else "duplicate_resolved")
                        if (phase == "firing" and previous_phase == "firing" and matched_scope
                                and item.get("alert_intake_revision") in versions
                                and item["state"] != "closed" and item["alert_status"] == "firing"):
                            deliveries[(scope.id, "live")] = item["id"]
                    continue

                if phase == "firing" and group and (item := active_event(
                        db, compatible_group_keys(receiver, scope, group_signature, group_labels), instance, start,
                        duration_seconds(policy.window))):
                    earlier_resolution = db.execute(
                        "SELECT 1 FROM team_alert_member WHERE event=? AND phase='resolved' AND target=? LIMIT 1",
                        (item["id"], instance)).fetchone()
                    change = {"kind": "instance_retriggered" if earlier_resolution else "instance_joined",
                              "instance": instance, "started_at": start, "received_at": now}
                    record_member(db, key=key, item=item, group=group, signature=signature,
                                  target=instance, alert=alert, phase=phase, now=now)
                    item.update(alert_episode_changed_at=now, alert_window_change=change)
                    if start >= item.get("alert_latest_joined_started_at", start):
                        item.update(alert_latest_joined_started_at=start, alert_latest_joined_instance=instance)
                    self.save(db, item, keep_lease=True)
                    self.audit(db, item["id"], "receiver:" + receiver.id, "alert_member_added", details=change)
                    receipt["grouped"] += 1
                    receipt["matched"] += 1
                    deliveries[(scope.id, "live")] = item["id"]
                    continue
                title = redact(str(labels.get("alertname") or "监控告警")).strip()[:180]
                event = {"id": uuid4().hex, "receiver": receiver.id, "source": receiver.provider,
                         "scope": scope.id if scope else None, "service": service_summary(scope) if scope else None,
                         "job": scope.default_metrics().labels["job"] if scope else None,
                         "scope_revision": scope.revision() if scope else None, "title": title,
                         "label_match": match_labels, "label_signature": signature, "label_match_revision": capture_revision,
                         "label_match_keys": captured_keys, "label_parser_revision": parser_revision,
                         "binding_status": binding_status,
                         "state": "queued" if scope and receiver.auto_investigate and phase == "firing" else "pending",
                         "alert_status": phase, "alert_started_at": start, "created": now, "updated": now, "flow_ids": [],
                         "question": (f"调查{scope.name}的告警「{title}」，"
                                      f"围绕{alert_topic(title)}结合监控定位异常阶段。")[:600] if scope else "",
                         "window": policy.window, "baseline_offset": policy.baseline_offset, "model": policy.model,
                         "anchor": min(now - (scope.metric_lag_seconds() if scope else 0),
                                       start + duration_seconds(policy.window)), "notes": []}
                if scope and phase == "firing":
                    event["alert_intake_revision"] = revision
                elif not scope and group_signature:
                    event["pending_group_signature"] = group_signature
                record_member(db, key=key, item=event, group=group, signature=signature,
                              target=instance, alert=alert, phase=phase, now=now)
                self.insert(db, event, key)
                self.audit(db, event["id"], "receiver:" + receiver.id, "alert_" + phase,
                           details={"instance": instance, "started_at": start, "resolved_at": event.get("alert_resolved_at")})
                if scope and phase == "firing":
                    deliveries[(scope.id, "live")] = event["id"]
                receipt["matched" if scope else "pending"] += 1
                if not scope:
                    count_reason(binding_status)
            if truncated:
                receipt["last_truncation"] = {"at": now, "omitted": truncated}
            else:
                prior = db.execute("SELECT json_extract(data,'$.last_truncation') FROM team_receiver_receipt WHERE id=?",
                                   (receiver.id,)).fetchone()
                if prior and prior[0]:
                    receipt["last_truncation"] = json.loads(prior[0])
            db.execute("INSERT INTO team_receiver_receipt VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                       (receiver.id, json.dumps(receipt)))
            if deliveries:
                db.executemany("INSERT INTO team_alert_delivery(scope,receiver,kind,revision,at) VALUES (?,?,?,?,?) "
                               "ON CONFLICT(scope,receiver,kind) DO UPDATE SET revision=excluded.revision,at=excluded.at",
                               ((scope, receiver.id, kind, revision, now) for scope, kind in deliveries))
                db.executemany("INSERT INTO team_alert_delivery_event VALUES (?,?,?,?,?) "
                               "ON CONFLICT(scope,receiver) DO UPDATE SET revision=excluded.revision,"
                               "at=excluded.at,event=excluded.event",
                               ((scope, receiver.id, revision, now, event)
                                for (scope, kind), event in deliveries.items() if kind == "live" and event))
        return receipt

    def delivery_coverage(self, catalog, identity, scope, *, include_setup=False):
        receivers = [item for item in catalog.alert_receivers if any(route.scope == scope.id for route in item.routes)]
        if not receivers:
            return {"state": "missing_route", "receivers": []}
        allowed = [item for item in receivers if identity.groups & item.review_groups]
        if not allowed:
            return {"state": "restricted", "receivers": []}
        versions_by_receiver = {receiver.id: delivery_versions(receiver, scope.id) for receiver in allowed}
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            watches = watches_for(db, scope, identity) if include_setup and scope.can_operate(identity) else {}
            observations = {(receiver, kind, revision): (at, event) for receiver, kind, revision, at, event in db.execute(
                "SELECT delivery.receiver,delivery.kind,delivery.revision,delivery.at,COALESCE(pointer.event,"
                "(SELECT event.id FROM team_event AS event WHERE delivery.scope=event.scope AND delivery.at=event.created "
                "AND delivery.receiver=event.receiver ORDER BY event.id LIMIT 1)) "
                "FROM team_alert_delivery AS delivery LEFT JOIN team_alert_delivery_event AS pointer "
                "ON delivery.scope=pointer.scope AND delivery.receiver=pointer.receiver AND delivery.kind='live' "
                "AND delivery.revision=pointer.revision AND delivery.at=pointer.at WHERE delivery.scope=?", (scope.id,))}
            reviews = {}
            active_events = {}
            if include_setup:
                scope_revision = scope.revision()
                for receiver in allowed:
                    pending = db.execute("SELECT data FROM team_event WHERE receiver=? AND scope IS NULL AND state='pending' "
                                         "ORDER BY created DESC,id DESC LIMIT 5", (receiver.id,)).fetchall()
                    rejection = db.execute("SELECT data FROM team_receiver_rejection WHERE id=?", (receiver.id,)).fetchone()
                    reviews[receiver.id] = {"pending": [self.pending_delivery(json.loads(raw), receiver, scope, identity)
                                                        for raw, in pending],
                                            "rejection": json.loads(rejection[0]) if rejection else None}
                    active = db.execute(
                        "SELECT event.id,COALESCE((SELECT MAX(member.started) FROM team_alert_member AS member "
                        "WHERE member.event=event.id AND member.phase='firing'),json_extract(data,'$.alert_started_at'),created) "
                        "AS latest_trigger FROM team_event AS event "
                        "WHERE scope=? AND receiver=? AND state<>'closed' AND alert_key IS NOT NULL "
                        "AND json_extract(data,'$.alert_status')='firing' AND json_extract(data,'$.scope_revision')=? "
                        "AND json_extract(data,'$.alert_intake_revision') IN (SELECT value FROM json_each(?)) "
                        "ORDER BY latest_trigger DESC,created DESC,id DESC LIMIT 1",
                        (scope.id, receiver.id, scope_revision, json.dumps(versions_by_receiver[receiver.id])),
                    ).fetchone()
                    if active:
                        active_events[receiver.id] = {"id": active[0], "started_at": active[1]}
        rows = []
        for receiver in allowed:
            versions = versions_by_receiver[receiver.id]
            revision = versions[0]
            visible_deliveries = {kind: value for (key, kind, version), value in observations.items()
                                  if key == receiver.id and version in versions}
            live_at, event_id = visible_deliveries.get("live", (None, None))
            test_at, _ = visible_deliveries.get("test", (None, None))
            row = {"id": receiver.id, "provider": receiver.provider, "auto_investigate": receiver.auto_investigate,
                   "credential_configured": bool(os.getenv(receiver.token_env)),
                   "last_live_at": live_at, "last_test_at": test_at}
            if include_setup:
                title, _, method, _ = ALERTS[receiver.provider]
                guide_step, detail, docs = GUIDES[receiver.provider]
                row.update(provider_name=title, url=f"/api/team/receivers/{receiver.id}/webhook",
                           latest_event=event_id, latest_active_event=active_events.get(receiver.id),
                           revision=revision, format="mapping" if receiver.mapping else method,
                           guide={"step": guide_step, "detail": detail, "docs": docs}, delivery_review=reviews[receiver.id],
                           routes=[])
                watch = watches.get(receiver.id)
                if watch:
                    if watch["revision"] in versions:
                        row["intake_watch"] = watch
                    else:
                        row["intake_watch"] = {key: watch[key] for key in
                                               ("started_at", "expires_at", "status", "last_seen_at", "attempts")}
                        row["intake_watch"].update(active=False, invalidated_reason="routing_changed")
                for route in receiver.routes:
                    if route.scope != scope.id:
                        continue
                    filters = dict(route.labels)
                    environment = receiver.scope_labels.get("environment", "environment")
                    if not any(key in filters for key in scope_label_keys(receiver, "environment")):
                        filters[environment] = scope.id.split("/")[1]
                    visible_filters = {key: redact(value) for key, value in filters.items()}
                    state, target = route_alert(receiver, routing_labels(receiver, filters))
                    examples = receiver.provider in ("grafana", "alertmanager", "vmalert") or method == "template"
                    preview = None
                    if not receiver.mapping and visible_filters == filters:
                        cloudwatch = scope.default_metrics().cloudwatch
                        if receiver.provider == "aws" and cloudwatch:
                            preview = cloudwatch_sample(cloudwatch, scope.id.split("/")[1], filters)
                        elif examples:
                            preview = sample(receiver.provider, {**filters, "opsdesk_test": "true"}, method)
                    row["routes"].append({"labels": visible_filters,
                        "state": state if target in (None, scope.id) else "unmatched",
                        "preview_sample": preview})
            rows.append(row)
        return {"state": "visible", "receivers": rows}

    @staticmethod
    def pending_delivery(item, receiver, scope, identity):
        labels = item["label_match"]
        checked = route_saved_alert(receiver, item)
        status, target = checked or (None, None)
        return {"id": item["id"], "title": item["title"], "received_at": item["created"],
                "original_status": item["binding_status"],
                "current_status": "other_service" if target and target != scope.id else status,
                "label_issues": closest_route_issues(receiver, labels, scope.id) if checked else [],
                "can_assign_here": scope.can_operate(identity) and scope.id in manual_targets(receiver, labels)}

    def receiver_rejected(self, receiver, reason):
        row = {"at": time(), "reason": reason}
        with self.store.write() as db:
            db.execute("INSERT INTO team_receiver_rejection VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                       (receiver.id, json.dumps(row)))
        ALERT_OUTCOMES.labels(receiver.provider, reason).inc()

    def receiver_snapshots(self, receivers, *, include_pending=False):
        if not receivers:
            return {}
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT authorized.value,receipt.data,rejection.data FROM json_each(?) AS authorized "
                "LEFT JOIN team_receiver_receipt AS receipt ON receipt.id=authorized.value "
                "LEFT JOIN team_receiver_rejection AS rejection ON rejection.id=authorized.value",
                (json.dumps([receiver.id for receiver in receivers]),))
            snapshots = {
                identifier: {"receipt": json.loads(receipt) if receipt else None,
                             "rejection": json.loads(rejection) if rejection else None}
                for identifier, receipt, rejection in rows
            }
            if include_pending:
                for identifier, snapshot in snapshots.items():
                    count, latest = db.execute(
                        "SELECT (SELECT COUNT(*) FROM team_event WHERE receiver=:receiver AND scope IS NULL AND state='pending'),"
                        "(SELECT id FROM team_event WHERE receiver=:receiver AND scope IS NULL AND state='pending' "
                        "ORDER BY created DESC,id DESC LIMIT 1)", {"receiver": identifier}).fetchone()
                    snapshot.update(pending_count=count, latest_pending_event=latest)
        return snapshots

    def visible(self, item, catalog, identity):
        if item.get("scope"):
            scope = scope_for(catalog, item["scope"])
            return bool(scope and identity.can_access(scope))
        receiver = receiver_for(catalog, item.get("receiver"))
        return bool(receiver and identity.expires_at > time() and identity.groups & receiver.review_groups)

    @staticmethod
    def public(item):
        values = {key: value for key, value in item.items()
                  if key not in {"label_match", "label_signature", "label_match_revision", "label_match_keys", "label_parser_revision",
                                 "actor", "scope_revision", "checkpoint", "retry", "history", "assignment_route_revision",
                                 "pending_group_signature",
                                 "archived_evidence", "verification_run", "verification_anchor", "verification_samples",
                                 "assignment_dispatch", "continuation", "shift_assignment", "alert_intake_revision",
                                 "investigation_episode_at", "disposition_revision"}}
        if not item.get("archived"):
            shift = item.get("shift_assignment", {})
            values.update(assignee=shift.get("owner"), awaiting_handoff=bool(shift.get("pending") and item["state"] != "closed"))
            values["pending_retry_id"] = (item.get("retry") or {}).get("evidence_id")
            if item.get("scope"):
                values["recovery_revision"] = recovery_revision(item)
        else:
            values.pop("task_issue", None)
            values.pop("alert_window_change", None)
        values["continuing_evidence"] = bool(item.get("continuation") and not item.get("archived"))
        values["investigation_outdated"] = investigation_outdated(item)
        values["history"] = [{key: entry.get(key) for key in ("attempt_id", "reason", "archived_at", "anchor", "window", "result_id",
                                                           "verification_anchor", "recovery_status")}
                             for entry in item.get("history", [])]
        for entry, summary in zip(item.get("history", []), values["history"]):
            summary["verification_sample_count"] = len(entry.get("verification_samples") or {})
        values["verification_outdated"] = bool(item.get("verification_id") and
                                               (values["investigation_outdated"] or verification_outdated(item)))
        if values["verification_outdated"]:
            values["recovery_status"] = "insufficient"
        return values

    def rows(self, catalog, identity):
        scopes = [item.id for item in catalog.services if identity.can_access(item)]
        receivers = [item.id for item in catalog.alert_receivers if identity.groups & item.review_groups]
        with closing(self.store.connect()) as db:
            rows = db.execute("SELECT data FROM team_event WHERE scope IN (SELECT value FROM json_each(?)) OR "
                              "(scope IS NULL AND receiver IN (SELECT value FROM json_each(?))) ORDER BY created DESC LIMIT 100",
                              (json.dumps(scopes), json.dumps(receivers))).fetchall()
        return [self.public(item) for row in rows if self.visible(item := json.loads(row[0]), catalog, identity)]

    def queue(self, catalog, identity, mode, service, before, limit):
        scopes = [item.id for item in catalog.services if identity.can_access(item)]
        if service is not None:
            if service not in scopes:
                raise HTTPException(404, "找不到当前身份可访问的服务。")
            scopes = [service]
        if not scopes:
            return {"items": [], "total": 0, "next": None}

        access = "scope IN (SELECT value FROM json_each(?))"
        access_args = (json.dumps(scopes),)
        owner = "json_extract(data,'$.shift_assignment.owner')"
        pending = "json_extract(data,'$.shift_assignment.pending')"
        condition, filters = {
            "open": ("state != 'closed'", ()),
            "mine": (f"state != 'closed' AND {owner} = ?", (identity.subject,)),
            "handoff": (f"state != 'closed' AND {pending} = 1", ()),
            "closed": ("state = 'closed'", ()),
        }[mode]
        args = (*access_args, *filters)
        boundary = ""
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            if before:
                # The cursor stays usable when its event changes status or assignee.
                cursor = db.execute(f"SELECT created,id FROM team_event WHERE {access} AND id=?",
                                    (*access_args, before)).fetchone()
                if not cursor:
                    raise HTTPException(404, "分页位置已失效，请返回第一页。")
                boundary, args = "AND (created,id) < (?,?)", (*args, *cursor)
            total, = db.execute(f"SELECT COUNT(*) FROM team_event WHERE {access} AND {condition}",
                                (*access_args, *filters)).fetchone()
            rows = db.execute(f"SELECT id,data,(SELECT json_object('prometheus_url',json_extract(result,'$.prometheus_url'),"
                              "'metric_routes',json_extract(result,'$.metric_routes')) FROM runs "
                              "WHERE runs.id=json_extract(team_event.data,'$.result_id')) "
                              f"FROM team_event WHERE {access} AND {condition} {boundary} "
                              "ORDER BY created DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        if identity.expires_at <= time():
            return {"items": [], "total": 0, "next": None}
        services = {scope.id: scope for scope in catalog.services if scope.id in scopes}
        revisions = {}
        fields = ("id", "title", "service", "source", "state", "created", "assignee", "awaiting_handoff", "recovery_status")
        items = []
        for _, raw, source_snapshot in rows[:limit]:
            item = json.loads(raw)
            if self.visible(item, catalog, identity):
                values = self.public(item)
                if item["state"] != "closed" and item.get("verification_id"):
                    key = item["scope"]
                    if key not in revisions:
                        revisions[key] = services[key].revision()
                    if (item.get("scope_revision") != revisions[key] or source_snapshot is None
                            or report_metric_source_issue(services[key], json.loads(source_snapshot))):
                        values["recovery_status"] = "insufficient"
                items.append({key: values.get(key) for key in fields})
        return {"items": items, "total": total, "next": rows[limit - 1][0] if len(rows) > limit else None}

    def unassigned(self, catalog, identity, before, limit):
        if identity.expires_at <= time():
            return {"items": [], "total": 0, "next": None}
        receivers = json.dumps([item.id for item in reviewable_receivers(catalog, identity)])
        condition = "receiver IN (SELECT value FROM json_each(?))"
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            total, = db.execute(f"SELECT COUNT(*) FROM team_event WHERE scope IS NULL AND {condition}", (receivers,)).fetchone()
            boundary, args = "", (receivers,)
            if before:
                cursor = db.execute(f"SELECT created,id FROM team_event WHERE {condition} AND id=?", (receivers, before)).fetchone()
                if not cursor:
                    raise HTTPException(404, "分页位置已失效，请返回最新一页。")
                boundary, args = "AND (created,id) < (?,?)", (*args, *cursor)
            rows = db.execute(f"SELECT id,data FROM team_event WHERE scope IS NULL AND {condition} {boundary} "
                              "ORDER BY created DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        items = [self.public(item) for _, raw in rows[:limit] if self.visible(item := json.loads(raw), catalog, identity)]
        return {"items": items, "total": total, "next": rows[limit - 1][0] if len(rows) > limit else None}

    def get(self, db, identifier, catalog, identity):
        row = db.execute("SELECT data,lease FROM team_event WHERE id=?", (identifier,)).fetchone()
        if not row or not self.visible(item := json.loads(row[0]), catalog, identity):
            raise HTTPException(404, "找不到当前身份可访问的事件。")
        return item, row[1]

    @staticmethod
    def retry_verification_sample(row, instance_probes):
        return row.get("current") is None or (row["probe"] in instance_probes and not instance_snapshot(row, "current")["complete"])

    def verification_retry_targets(self, item, scope):
        if (not scope or item["scope_revision"] != scope.revision() or item["state"] != "complete"
                or not item.get("verification_id") or item.get("continuation") or investigation_outdated(item)
                or verification_outdated(item)):
            return {}
        samples = item.get("verification_samples") or {}
        instance_probes = {rule.probe for rule in scope.recovery if rule.per_instance}
        missing = {key for key, row in samples.items() if self.retry_verification_sample(row, instance_probes)}
        if instance_probes:
            report = self.store.get_run(item["verification_id"]) or {}
            for row in report.get("evidence", ()):
                if row["probe"] in instance_probes and row["id"] in samples and any(
                        instance["current"] is None or instance["samples"] is None
                        for instance in (row.get("instance_recovery") or {}).get("items", ())):
                    missing.add(row["id"])
        targets = {}
        for rule in scope.recovery:
            required = dict.fromkeys((f"V:{rule.probe}", f"V:{rule.sample_probe}"))
            affected = [key for key in required if key in missing]
            if affected:
                targets[rule.probe] = affected
        return targets

    def detail(self, identifier, catalog, identity, attempt_id=None, *, after=None):
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            item, _ = self.get(db, identifier, catalog, identity)
            scope = scope_for(catalog, item.get("scope"))
            history = experience_history(db, identifier, scope) if scope and not attempt_id else []
            can_rate_trial = bool(scope and not attempt_id and scope.can_operate(identity) and feedback_allowed(item))
            feedback = current_feedback(db, item, identity.subject) if can_rate_trial else None
            audit = self.audit_page(db, identifier)
            instances, instance_list_truncated = member_activity(db, identifier) if item.get("receiver") else ([], False)
        if attempt_id:
            snapshot = next((entry for entry in item.get("history", []) if entry["attempt_id"] == attempt_id), None)
            if not snapshot:
                raise HTTPException(404, "未找到该次取证。")
            item = {**item, **snapshot, "verification_samples": snapshot.get("verification_samples"),
                    "checkpoint": None, "archived": True}
        events, timeline_reset = self.store.team_flow_page(item["flow_ids"], after if not attempt_id else None)
        draft = self.store.get_inquiry(item["checkpoint"]) if item.get("checkpoint") else None
        reports = [self.store.get_run(item[key]) if item.get(key) else None for key in ("result_id", "verification_id")]
        fields = ("evidence", "citations", "hypotheses", "recommendations", "operator_plan", "model_execution", "runbooks", "unverified", "anchor",
                  "window_seconds", "baseline_offset_seconds", "recovery_status", "duration_ms", "continued_from", "new_queries")
        investigation, verification = [{name: record[name] for name in fields if name in record} if record else None
                                       for record in reports]
        if investigation and verification and reports[1].get("recovery_of") == reports[0].get("id"):
            rules = [rule for rule in reports[0].get("ops_recovery", ()) if "sample_probe" in rule]
            history_fields = historical_sample_fields(rules, investigation.get("evidence", ()))
            verification["evidence"] = [{**history_fields.get(row["id"], {}), **row} for row in verification.get("evidence", ())]
        memory = (reports[0] or (draft["state"] if draft else {})).get("memory", [])
        related = [entry for entry in memory if entry.get("event_id")] if scope else []
        current = current_experience(self.store, scope, related)
        related = [{**entry, "active": entry["id"] in current} for entry in related]
        edit_experience = bool(scope and not attempt_id and scope.can_edit_knowledge(identity))
        export_replay = bool(scope and not attempt_id and scope.can_export_replay(identity)
                             and item["state"] in ("complete", "closed") and all(reports))
        earliest = (max(item["changed_at"], investigation["anchor"], item.get("alert_episode_changed_at", 0))
                    + investigation["window_seconds"]
                    + (scope.metric_lag_seconds() if scope else 0)
                    if item.get("changed_at") and investigation else None)
        rules = (reports[0] or {}).get("ops_recovery", [])
        revision = scope.revision() if scope else None
        scope_changed = bool(scope and not attempt_id and item["state"] != "closed" and item.get("scope_revision") != revision)
        source_issue = (report_metric_source_issue(scope, reports[0])
                        if scope and not attempt_id and item["state"] != "closed" and not scope_changed else None)
        configuration_changed = bool(scope and not attempt_id and item["state"] != "closed" and investigation
                                     and (scope_changed or source_issue
                                          or (reports[0].get("pilot_scope"), reports[0].get("catalog_revision")) !=
                                          (scope.id, revision)))
        followup = None
        if scope and verification and not attempt_id and item["state"] != "closed":
            followup = recovery_followup(verification, rules)
            next_end = followup.pop("next_window_end")
            if next_end is not None:
                followup["fresh_window_at"] = max(earliest or 0, next_end + scope.metric_lag_seconds())
        values = self.public(item)
        if configuration_changed and verification:
            values["recovery_status"] = "insufficient"
        progress = None
        pending_verification = item.get("resume_work") == "verify" or item["state"] in ("verify_queued", "verifying")
        stale_window = bool(not attempt_id and pending_verification and
                            (values["investigation_outdated"] or verification_outdated(item)))
        can_operate = bool(scope and not attempt_id and scope.can_operate(identity))
        retry_targets = self.verification_retry_targets(item, scope) if can_operate and verification and not configuration_changed else {}
        retry_rows = draft["state"]["evidence"] if draft else (investigation or {}).get("evidence", ())
        if (not attempt_id and pending_verification) or (attempt_id and item.get("verification_samples")):
            progress = {"anchor": item.get("verification_anchor"),
                        "window_seconds": (reports[0] or {}).get("window_seconds"),
                        "total": len({rule[key] for rule in rules for key in ("probe", "sample_probe")}),
                        "samples": list((item.get("verification_samples") or {}).values())}
        return {**values, "events": events, "timeline_reset": timeline_reset,
                "investigation": investigation, "verification": verification,
                "resume_requires_latest_window": bool(not attempt_id and item.get("resume_work") != "retry"
                                                      and resume_requires_latest_window(item)),
                "latest_alert_window_available_at": (latest_alert_window_end(item) + scope.metric_lag_seconds()
                                                     if scope and values["investigation_outdated"] else None),
                "shift_assignment": shift_details(item, identity) if scope and not attempt_id else None,
                "can_operate": can_operate,
                "retryable_evidence": [row["id"] for row in retry_rows if retry_candidate(row, scope.id)]
                if can_operate and not scope_changed and not configuration_changed and not values["investigation_outdated"] else [],
                "can_continue_evidence": bool(can_operate and scope and not scope_changed and not configuration_changed
                                              and item["state"] in TERMINAL and not values["investigation_outdated"]
                                              and not item.get("checkpoint")
                                              and not item.get("continuation") and not item.get("resume_work")
                                              and reports[0] and reports[0].get("evidence") and reports[0].get("metric_routes")),
                "can_rate_trial": can_rate_trial, "trial_feedback": feedback,
                "verification_progress": progress,
                "scope_configuration_changed": scope_changed,
                "verification_configuration_changed": configuration_changed,
                "metric_source_issue": source_issue,
                "verification_window_outdated": stale_window,
                "verification_followup": followup,
                "can_retry_verification": bool(retry_targets), "verification_retry_probes": list(retry_targets),
                "assignment_review": self.assignment_review(item, catalog, identity) if not attempt_id else None,
                "model_calls": self.store.model_usage(item["flow_ids"]),
                "experience_history": history, "related_experience": related,
                "can_edit_experience": edit_experience,
                "can_export_replay": export_replay,
                "checkpoint_evidence_count": len(draft["state"]["evidence"]) if draft else None,
                "replay_layers": [{"value": key, "label": title} for key, title in EXPORT_LAYERS.items()] if export_replay else [],
                "replay_requirements": [{"probe": rule.probe, "title": PROBES[rule.probe].title} for rule in scope.recovery]
                if export_replay else [],
                "can_confirm_experience": bool(edit_experience and item.get("scope_revision") == scope.revision()
                                               and item.get("recovery_status") == "recovered" and item["state"] == "closed"),
                "draft_evidence": item.get("archived_evidence") if attempt_id else
                draft["state"]["evidence"] if draft and not investigation else None,
                "draft_hypotheses": hypotheses(draft["state"]) if draft and draft["state"]["evidence"] else [],
                "verify_available_at": earliest,
                "audit": list(reversed(audit["items"])), "audit_before": audit["before"],
                "alert_instance_activity": instances, "alert_instance_activity_truncated": instance_list_truncated}

    def record_rendered(self, identifier, payload, catalog, identity):
        received = time()
        accepted = []
        with self.store.write(immediate=True) as db:
            item, _ = self.get(db, identifier, catalog, identity)
            oldest = received - RENDER_RECEIPT_MAX_AGE
            if payload.watch_id:
                watch = db.execute("SELECT opened FROM team_progress_watch WHERE event=? AND viewer=? AND watch_id=?",
                                   (identifier, identity.subject, payload.watch_id)).fetchone()
                if watch is None:
                    return {"recorded": 0}
                oldest = max(oldest, watch[0])
            tracked = db.execute(
                "SELECT seq, json_extract(event,'$.written_at') FROM flow_event "
                "WHERE seq IN (SELECT value FROM json_each(?)) AND flow_id IN (SELECT value FROM json_each(?)) "
                "AND json_extract(event,'$.written_at') BETWEEN ? AND ?",
                (json.dumps(payload.sequences), json.dumps(item["flow_ids"]), oldest, received),
            ).fetchall()
            for seq, written in tracked:
                delay = received - written
                row = db.execute("INSERT OR IGNORE INTO team_render_receipt(evidence_seq,received_at,delay_seconds) VALUES (?,?,?)",
                                 (seq, received, delay))
                if row.rowcount:
                    accepted.append(delay)
        for delay in accepted:
            UI_EVIDENCE_DISPLAY.observe(delay)
        return {"recorded": len(accepted)}

    def watch_progress(self, identifier, payload, catalog, identity):
        with self.store.write(immediate=True) as db:
            item, _ = self.get(db, identifier, catalog, identity)
            if not item.get("scope"):
                raise HTTPException(409, "确认服务后可跟踪调查进度。")
            now = time()
            expires = min(now + PROGRESS_WATCH_SECONDS, identity.expires_at) if payload.visible else None
            db.execute("DELETE FROM team_progress_watch WHERE updated < ?", (now - RENDER_RECEIPT_MAX_AGE,))
            # Keep a brief record of a close so a delayed heartbeat cannot reopen that browser view.
            watch = db.execute("INSERT INTO team_progress_watch VALUES (?,?,?,?,?,?) ON CONFLICT(event,viewer,watch_id) DO UPDATE "
                               "SET updated=excluded.updated,expires_at=excluded.expires_at "
                               "WHERE team_progress_watch.expires_at IS NOT NULL",
                               (identifier, identity.subject, payload.watch_id, now, now, expires))
            if watch.rowcount and expires and expires > now and item.get("receiver"):
                scope = scope_for(catalog, item["scope"])
                if scope and scope.can_operate(identity):
                    if item.get("first_operator_view_at") is None:
                        item["first_operator_view_at"] = now
                        self.save(db, item, keep_lease=True)
                        self.audit(db, identifier, identity.subject, "event_opened")
                    if item.get("alert_intake_revision") and can_check_receiver(scope, receiver := receiver_for(catalog, item["receiver"]), identity):
                        attempt = current_onboarding(db, identity.subject)
                        if note_formal_view(db, attempt, item, delivery_versions(receiver, scope.id), scope, now):
                            self.audit(db, identifier, identity.subject, "onboarding_view:" + attempt["id"])
        return {"ok": True}

    @staticmethod
    def actor(identity):
        return {"subject": identity.subject, "groups": sorted(identity.groups), "expires_at": identity.expires_at}

    def assignment_review(self, item, catalog, identity):
        if item.get("scope") or item["state"] != "pending" or not self.visible(item, catalog, identity):
            return None
        receiver = receiver_for(catalog, item["receiver"])
        labels = item["label_match"]
        compatible = manual_targets(receiver, labels)
        scope_keys = {key for dimension in SCOPE_KEYS for key in scope_label_keys(receiver, dimension)}
        status, target = route_saved_alert(receiver, item) or ("saved_labels_incomplete", None)
        targets = [service_summary(scope) for scope in catalog.services if scope.id in compatible and scope.can_operate(identity)]
        matched = next((service for service in targets if service["id"] == target), None)
        return {"routing_status": status, "targets": targets,
                "rule_match": {"service": matched, "revision": delivery_revision(receiver)} if matched else None,
                "scope_labels": {key: redact(labels[key]) if labels[key] is not None else None
                                 for key in sorted(scope_keys) if key in labels}}

    def assign(self, identifier, payload, catalog, identity):
        reason = redact(payload.reason).strip()
        if not reason and payload.route_revision is None:
            raise HTTPException(422, "请输入确认服务范围的依据。")
        with self.store.write(immediate=True) as db:
            item, lease = self.get(db, identifier, catalog, identity)
            review = self.assignment_review(item, catalog, identity)
            if not review or lease:
                raise HTTPException(409, "事件已变化，只有待归属告警可以确认服务。")
            if not any(target["id"] == payload.service for target in review["targets"]):
                raise HTTPException(403, "该服务不在当前授权和告警范围内。")
            if payload.route_revision is not None:
                matched = review["rule_match"]
                if not matched or matched["revision"] != payload.route_revision or matched["service"]["id"] != payload.service:
                    raise HTTPException(409, "当前路由或匹配结果已变化，请刷新事件后再次核对。")
                reason = "按当前接收器规则核对，保存的告警标签唯一匹配该服务。"
            scope = scope_for(catalog, payload.service)
            receiver = receiver_for(catalog, item["receiver"])
            policy = scope.alert_investigation or AlertInvestigation()
            now = time()
            firing = item["alert_status"] == "firing"
            previous = item["binding_status"]
            item.update(scope=scope.id, service=service_summary(scope), scope_revision=scope.revision(),
                        job=scope.default_metrics().labels["job"], binding_status="assigned", actor=self.actor(identity),
                        state="queued" if firing else "pending", updated=now,
                        assignment_dispatch=routing_revision(receiver) if firing else None,
                        question=(f"调查{scope.name}的告警「{item['title']}」，"
                                  f"围绕{alert_topic(item['title'])}结合监控定位异常阶段。")[:600],
                        window=policy.window, baseline_offset=policy.baseline_offset, model=policy.model,
                        anchor=min(now - scope.metric_lag_seconds(), item["alert_started_at"] + duration_seconds(policy.window)),
                        assignment_route_revision=payload.route_revision,
                        assignment={"by": identity.subject, "at": now, "reason": reason, "previous_status": previous})
            if firing:
                item.setdefault("evidence_requested_at", now)
            group_signature = item.pop("pending_group_signature", None)
            if firing and payload.route_revision and group_signature:
                db.execute("UPDATE team_alert_member SET group_key=? WHERE event=? AND phase='firing' AND group_key IS NULL",
                           (scoped_group_key(receiver, scope, group_signature), identifier))
            db.execute("UPDATE team_event SET scope=?,state=?,data=? WHERE id=?",
                       (scope.id, item["state"], json.dumps(item, ensure_ascii=False), identifier))
            if payload.route_revision:
                self.audit(db, identifier, identity.subject, "alert_rule_assigned",
                           details={"service": scope.id, "receiver": receiver.id, "route_revision": payload.route_revision})
            else:
                self.audit(db, identifier, identity.subject, "alert_assigned")
        return {**self.public(item), "can_operate": True}

    def create_manual(self, payload, catalog, identity):
        scope = catalog.resolve(payload.service, identity)
        scope.require_operator(identity)
        question = redact(payload.question).strip()
        if not question:
            raise ValueError("请填写调查问题。")
        with self.store.write(immediate=True) as db:
            if payload.submission_id:
                key = (identity.subject, "manual", payload.submission_id)
                fingerprint = submission_fingerprint(payload, question=question)
                if previous := prior_submission(db, key, fingerprint):
                    item, _ = self.get(db, previous, catalog, identity)
                    return self.public(item)
            policy = scope.alert_investigation or AlertInvestigation()
            window = payload.window or policy.window
            offset = payload.baseline_offset or policy.baseline_offset
            AlertInvestigation(window=window, baseline_offset=offset)
            now = time()
            item = {"id": uuid4().hex, "scope": scope.id, "service": service_summary(scope),
                    "job": scope.default_metrics().labels["job"],
                    "scope_revision": scope.revision(), "title": question[:150], "question": question, "source": "手动调查",
                    "actor": self.actor(identity), "state": "queued", "created": now, "updated": now,
                    "anchor": requested_time(payload.at) or now - scope.metric_lag_seconds(), "window": window, "baseline_offset": offset,
                    "model": policy.model, "flow_ids": [], "notes": []}
            self.insert(db, item)
            self.audit(db, item["id"], identity.subject, "manual_created")
            if payload.submission_id:
                record_submission(db, key, item["id"], fingerprint)
        return self.public(item)

    def action(self, identifier, payload, catalog, identity):
        action = payload.action
        if payload.plan_reference and action != "note":
            raise HTTPException(422, "处置建议只能与现场记录一起保存。")
        details = None
        with self.store.write(immediate=True) as db:
            item, lease = self.get(db, identifier, catalog, identity)
            state = item["state"]
            scope = scope_for(catalog, item.get("scope"))
            if scope:
                scope.require_operator(identity)
            if not item.get("scope"):
                raise HTTPException(409, "事件暂不可操作。")
            note = redact(payload.note).strip() if action == "note" else None
            track_submission = payload.submission_id and scope and action in REPLAYABLE_EVENT_ACTIONS
            if track_submission:
                key = (identity.subject, action, payload.submission_id)
                normalized = {"note": note} if action == "note" else {}
                fingerprint = submission_fingerprint(payload, **normalized)
                if prior_submission(db, key, fingerprint, event=identifier):
                    return {**self.public(item), "shift_assignment": shift_details(item, identity)}
            if state == "closed":
                raise HTTPException(409, "事件暂不可操作。")
            changes_recovery = action == "verify" or (action == "note" and payload.changed_at is not None)
            if (changes_recovery and payload.recovery_revision is not None
                    and not compare_digest(payload.recovery_revision, recovery_revision(item))):
                raise HTTPException(409, "处置时间、调查或复测记录已更新，请先核对当前记录。")
            if action in ("resume", "retry_probe") and item.get("scope_revision") != scope.revision():
                raise HTTPException(409, "服务范围或验收策略已变更，请按原窗口重新调查。")
            if investigation_outdated(item) and (action in ("verify", "retry_verification", "close") or
                                                 (action == "resume" and item.get("resume_work") == "verify")):
                raise HTTPException(409, "调查尚未覆盖新到达的告警，请先调查最新告警窗口，再复测或关单。")
            if item.get("continuation") and action in ("verify", "retry_verification", "retry_probe", "close", "rescope", "reinvestigate",
                                                       "latest_alert_window"):
                raise HTTPException(409, "请继续或结束当前补查，再开始其他调查或复测操作。")
            if action in SHIFT_ACTIONS:
                action, details = change_shift(item, payload, identity)
            elif action == "note":
                if not note:
                    raise ValueError("请输入处置或现场补充。")
                changed = requested_time(payload.changed_at)
                if changed is not None and state not in TERMINAL:
                    raise HTTPException(409, "结束正在执行的步骤后才能记录处置完成时间。")
                entry = {"at": time(), "actor": identity.subject, "text": note, "changed_at": changed}
                if changed is not None:
                    details = {"changed_at": changed, "previous_changed_at": item.get("changed_at")}
                if payload.plan_reference:
                    reference = payload.plan_reference
                    plan = disposition_plan(db, item, reference.result_id, reference.section)
                    if not plan:
                        raise HTTPException(409, "无法关联这条建议，请在当前事件中重新选择。现场记录尚未保存。")
                    entry["plan_reference"] = plan
                    details = {**(details or {}), "plan_reference": {key: plan[key] for key in ("result_id", "section", "title")}}
                item["notes"].append(entry)
                if changed is not None and changed != item.get("changed_at"):
                    if item.get("verification_id") or item.get("verification_samples"):
                        item.setdefault("history", []).append(archive_attempt(item, uuid4().hex, "disposition_time", time()))
                    item.update(RESET_VERIFICATION, changed_at=changed, disposition_revision=item.get("disposition_revision", 0) + 1,
                                resume_work="retry" if item.get("retry") else None)
            elif action in ("pause", "takeover") and state in PAUSABLE:
                if state in ("verify_queued", "verifying"):
                    item["resume_work"] = "verify"
                elif state in ("retry_queued", "retrying"):
                    item["resume_work"] = "retry"
                item["handoff"] = action == "takeover"
                item["state"] = "pausing" if lease else paused_state(item)
            elif action == "resume" and state in ("pending", "paused", "human", "failed"):
                work = item.get("resume_work")
                if work != "retry" and resume_requires_latest_window(item):
                    raise HTTPException(409, "已保存的调查早于新到达的告警，请先调查最新告警窗口。")
                if work == "verify" and verification_outdated(item):
                    raise HTTPException(409, "旧复测窗未完整覆盖新告警后的时段，请等待新窗口后重新复测。")
                if work == "retry" and not item.get("retry"):
                    raise HTTPException(409, "缺少原单项重试记录，请在证据列表重新选择。")
                destination = ("verify_queued" if work == "verify" else
                               "retry_queued" if work == "retry" else
                               "queued" if item.get("continuation") else
                               "complete" if item.get("result_id") and not item.get("checkpoint") else "queued")
                item.update(state=destination, message="", actor=self.actor(identity), handoff=False,
                            assignment_dispatch=False, lease_recoveries=0, resume_work=None if work == "retry" else work)
            elif (action == "continue_evidence" and not lease and state in TERMINAL and not
                  (item.get("checkpoint") or item.get("resume_work") or item.get("continuation"))):
                if investigation_outdated(item):
                    raise HTTPException(409, "原调查尚未覆盖新到达的告警，请先调查最新告警窗口。")
                record = db.execute("SELECT result FROM runs WHERE id=?", (item.get("result_id"),)).fetchone()
                prior = json.loads(record[0]) if record else {}
                if (item.get("scope_revision") != scope.revision() or prior.get("pilot_scope") != scope.id
                        or prior.get("catalog_revision") != scope.revision() or not prior.get("metric_routes")
                        or not prior.get("evidence")):
                    raise HTTPException(409, "原调查缺少可沿用证据或服务配置已变化，请按当前配置重新调查。")
                item.update(continuation={"from": prior["id"], "focus": redact(payload.focus).strip(),
                                         "flow_ids": list(item["flow_ids"]), "state": state},
                            state="queued", actor=self.actor(identity), handoff=False, message="", lease_recoveries=0)
            elif action == "discard_continuation" and not lease and state in TERMINAL and item.get("continuation"):
                pending = item["continuation"]
                row = db.execute("SELECT state FROM inquiry_checkpoint WHERE id=?", (item.get("checkpoint"),)).fetchone()
                evidence = json.loads(row[0]).get("evidence") if row else None
                flows = item["flow_ids"][len(pending["flow_ids"]):]
                if flows or evidence:
                    snapshot = {**item, **RESET_VERIFICATION, "flow_ids": flows, "result_id": None}
                    item.setdefault("history", []).append(
                        archive_attempt(snapshot, uuid4().hex, "continuation_discarded", time(), evidence))
                item.update(continuation=None, checkpoint=None, state=pending["state"], flow_ids=pending["flow_ids"],
                            handoff=False, message="已返回补查前的调查。")
            elif action in ("rescope", "reinvestigate", "latest_alert_window") and not lease and state in TERMINAL | {"pending"}:
                anchor, window, offset = item["anchor"], item["window"], item["baseline_offset"]
                if action == "rescope":
                    anchor = requested_time(payload.at)
                    if anchor is None:
                        raise ValueError("请输入新的故障窗结束时间。")
                    window, offset = payload.window or window, payload.baseline_offset
                    AlertInvestigation(window=window, baseline_offset=offset)
                    if (int(anchor), duration_seconds(window), duration_seconds(offset or window)) == (
                            int(item["anchor"]), duration_seconds(item["window"]),
                            duration_seconds(item["baseline_offset"] or item["window"])):
                        raise ValueError("新旧调查窗口相同。")
                elif action == "latest_alert_window":
                    if not investigation_outdated(item):
                        raise HTTPException(409, "当前调查已覆盖新增告警，请刷新事件后核对。")
                    readable_end = math.floor((time() - scope.metric_lag_seconds()) * 1000) / 1000
                    if readable_end < latest_alert_window_end(item):
                        raise HTTPException(409, "这条告警的监控数据尚未到可读取窗口，请稍后重试。")
                    anchor = latest_alert_anchor(item, readable_end)
                    details = {"previous_window_end": item["anchor"], "window_end": anchor}
                    if item.get("alert_window_change"):
                        details["alert"] = item["alert_window_change"]
                row = db.execute("SELECT state FROM inquiry_checkpoint WHERE id=?", (item.get("checkpoint"),)).fetchone()
                evidence = json.loads(row[0]).get("evidence", []) if row else None
                snapshot = archive_attempt(item, uuid4().hex, "window" if action == "rescope" else action, time(), evidence)
                if action != "latest_alert_window" or item["flow_ids"] or item.get("checkpoint") or item.get("result_id"):
                    item.setdefault("history", []).append(snapshot)
                item.update(RESET_VERIFICATION, anchor=anchor, window=window, baseline_offset=offset, scope_revision=scope.revision(),
                            job=scope.default_metrics().labels["job"], service=service_summary(scope),
                            state="queued", actor=self.actor(identity), flow_ids=[], result_id=None, checkpoint=None,
                            investigation_episode_at=item.get("alert_episode_changed_at", 0),
                            handoff=False, message="", last_retry=None, retry=None, assignment_dispatch=False, continuation=None)
            elif action == "retry_probe" and not lease and state in TERMINAL and not item.get("resume_work"):
                meta, _, _, row = lookup_retry(db, item, payload.evidence_id)
                item.update(state="retry_queued", actor=self.actor(identity), message="",
                            retry={**meta, "evidence_id": row["id"], "return_state": state}, lease_recoveries=0)
            elif (action == "verify" and state in TERMINAL and not lease and item.get("result_id") and item.get("changed_at")
                  and (not item.get("resume_work") or
                       (item["resume_work"] == "verify" and verification_outdated(item)))):
                prior = db.execute("SELECT result FROM runs WHERE id=?", (item["result_id"],)).fetchone()
                if not prior:
                    raise HTTPException(409, "原调查证据缺失，暂无法复测。")
                result = json.loads(prior[0])
                scope = scope_for(catalog, item["scope"])
                if (result.get("catalog_revision") != scope.revision()
                        or result.get("catalog_revision") != item.get("scope_revision") or result.get("pilot_scope") != scope.id):
                    raise HTTPException(409, "服务范围或验收策略已变更，请重新调查及复测。")
                try:
                    checked_contract(scope, result)
                    require_report_metric_sources(scope, result)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
                earliest = max(item["changed_at"], result["anchor"], item.get("alert_episode_changed_at", 0))
                earliest += result["window_seconds"]
                lag = scope.metric_lag_seconds()
                anchor = int((time() - lag) * 1000) / 1000
                if anchor < earliest:
                    message = ("处置后还需等待完整监控窗口或指标发布，暂不能复测。" if lag
                               else "处置后尚未形成一个完整调查窗口，不能验证恢复。")
                    raise HTTPException(409, message)
                if payload.verification_id:
                    if payload.verification_id != item.get("verification_id") or verification_outdated(item):
                        raise HTTPException(409, "复测结果已更新，请先核对当前窗口。")
                    saved = db.execute("SELECT result FROM runs WHERE id=?", (payload.verification_id,)).fetchone()
                    previous = json.loads(saved[0]) if saved else {}
                    if previous.get("recovery_of") != item["result_id"]:
                        raise HTTPException(409, "找不到当前调查对应的上一轮复测，请先核对复测记录。")
                    next_end = recovery_followup(previous, result.get("ops_recovery", ()))["next_window_end"]
                    if next_end is None:
                        raise HTTPException(409, "当前复测没有样本不足的项目，请核对最新结果。")
                    if anchor < next_end:
                        raise HTTPException(409, "下一完整窗口尚未可读，请在页面所示时间后复测。")
                if item.get("verification_id"):
                    item.setdefault("history", []).append(archive_attempt(item, uuid4().hex, "verification", time()))
                item.update(state="verify_queued", message="", actor=self.actor(identity),
                            verification_id=None, recovery_status=None, verification_run=uuid4().hex,
                            verification_anchor=anchor, verification_samples=None, resume_work=None, handoff=False)
                details = {"start": anchor - result["window_seconds"], "end": anchor, "changed_at": item["changed_at"],
                           "verification_id": item["verification_run"], "result_id": item["result_id"]}
                if payload.verification_id:
                    details["previous_verification_id"] = payload.verification_id
            elif action == "retry_verification" and not lease:
                if ((payload.verification_probe is not None or payload.verification_id is not None)
                        and (not payload.verification_id or payload.verification_id != item.get("verification_id"))):
                    raise HTTPException(409, "复测结果已更新，请查看当前缺测项后再补采。")
                targets = self.verification_retry_targets(item, scope)
                if payload.verification_probe is not None:
                    missing = set(targets.get(payload.verification_probe, ()))
                else:
                    missing = {key for keys in targets.values() for key in keys}
                if not missing:
                    raise HTTPException(409, "当前复测缺少可补采的读数，请核对结果或使用新窗口复测。")
                saved = db.execute("SELECT result FROM runs WHERE id=?", (item["result_id"],)).fetchone()
                if saved and (source_issue := report_metric_source_issue(scope, json.loads(saved[0]))):
                    raise HTTPException(409, source_issue)
                previous = archive_attempt(item, uuid4().hex, "verification_retry", time())
                item.setdefault("history", []).append(previous)
                retained = {key: row for key, row in item["verification_samples"].items()
                            if key not in missing}
                retried_titles = [row["title"] for key, row in item["verification_samples"].items() if key in missing]
                item.update(state="verify_queued", message="", actor=self.actor(identity), handoff=False,
                            verification_id=None, recovery_status=None, verification_run=uuid4().hex,
                            verification_samples=retained)
                details = {"previous_verification_id": previous["verification_id"], "retained_readings": len(retained),
                           "verification_id": item["verification_run"], "end": item.get("verification_anchor"),
                           "retry_titles": retried_titles}
            elif action == "close" and not lease and state == "complete" and item.get("recovery_status") == "recovered":
                scope = scope_for(catalog, item["scope"])
                if item["scope_revision"] != scope.revision():
                    raise HTTPException(409, "服务范围或验收策略已变更，请重新调查及复测后再关闭。")
                if not payload.verification_id or payload.verification_id != item.get("verification_id"):
                    raise HTTPException(409, "当前复测已更新或尚未核对，请在「处置及复测」查看当前结果后再关单。")
                runs = {key: json.loads(value) for key, value in db.execute(
                    "SELECT id,result FROM runs WHERE id IN (?,?)", (item.get("result_id"), item.get("verification_id")))}
                try:
                    report = runs.get(item.get("verification_id"))
                    if report and report.get("id") != payload.verification_id:
                        raise ValueError("复测报告编号与事件记录不一致，请重新复测。")
                    if (report and item.get("alert_episode_changed_at") and
                            report["anchor"] - report["window_seconds"] < item["alert_episode_changed_at"]):
                        raise ValueError("复测窗之后收到了新的告警，等待完整窗口后重新复测。")
                    prior = runs.get(item.get("result_id"))
                    require_report_metric_sources(scope, prior)
                    require_report_metric_sources(scope, report)
                    confirm_recovery(scope, prior, report,
                                     item.get("changed_at"), measurements, saved_samples=item.get("verification_samples"))
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
                details = {"verification_id": report["id"], "result_id": item["result_id"], "changed_at": item["changed_at"],
                           "start": report["anchor"] - report["window_seconds"], "end": report["anchor"],
                           "passed_checks": len(report["evidence"])}
                item.update(state="closed", closed_at=time(), closed_by=identity.subject, message="", task_issue=None)
            else:
                raise HTTPException(409, "事件状态已变化，或该操作缺少必需数据。")
            if action in ("rescope", "reinvestigate", "latest_alert_window", "retry_probe", "verify", "retry_verification"):
                item["lease_recoveries"] = 0
            if action in ("resume", "rescope", "reinvestigate", "latest_alert_window", "retry_probe", "verify", "retry_verification",
                          "continue_evidence", "discard_continuation"):
                item["task_issue"] = None
            item["updated"] = time()
            if state == "pending" and item["state"] == "queued":
                item.setdefault("evidence_requested_at", item["updated"])
            self.save(db, item, keep_lease=True)
            self.audit(db, identifier, identity.subject, action, details=details)
            if track_submission:
                record_submission(db, key, identifier, fingerprint)
        return {**self.public(item), "shift_assignment": shift_details(item, identity)}

    def experience(self, identifier, payload, catalog, identity):
        with self.store.write(immediate=True) as db:
            item, _ = self.get(db, identifier, catalog, identity)
            scope = scope_for(catalog, item.get("scope"))
            if not scope or not scope.can_edit_knowledge(identity):
                raise HTTPException(403, "当前身份没有维护该服务经验的权限。")
            change_experience(db, item, scope, identity, payload)
            self.audit(db, identifier, identity.subject,
                       "experience_confirmed" if payload.operation == "confirm" else "experience_withdrawn")
            return {"experience_history": experience_history(db, identifier, scope)}

    def trial_feedback(self, identifier, payload, catalog, identity):
        with self.store.write(immediate=True) as db:
            item, _ = self.get(db, identifier, catalog, identity)
            scope = scope_for(catalog, item.get("scope"))
            if not scope or not scope.can_operate(identity):
                raise HTTPException(403, "保存值班反馈需要该服务的事件操作权限。")
            if not feedback_allowed(item):
                raise HTTPException(409, "监控告警结束当前调查后才能记录值班反馈。")
            if (payload.result_id, payload.verification_id) != (item.get("result_id"), item.get("verification_id")):
                raise HTTPException(409, "调查或复测结果已更新，请退出反馈窗口，查看最新结果后填写。")
            feedback, changed = save_feedback(db, item, identity.subject, payload)
            if changed:
                self.audit(db, identifier, identity.subject, "trial_feedback")
            return feedback

    def export_replay(self, identifier, payload, catalog, identity):
        with closing(self.store.connect()) as db:
            item, _ = self.get(db, identifier, catalog, identity)
        scope = scope_for(catalog, item.get("scope"))
        if not scope or not scope.can_export_replay(identity):
            raise HTTPException(403, "当前身份没有此服务的试点样本导出权限。")
        if item["state"] not in ("complete", "closed") or not item.get("changed_at"):
            raise HTTPException(409, "事件须已有处置记录和已完成的复测。")
        prior, verification = (self.store.get_run(item[key]) if item.get(key) else None
                               for key in ("result_id", "verification_id"))
        if (not prior or not verification or verification.get("recovery_of") != prior["id"]
                or any(report.get("pilot_scope") != scope.id or report.get("catalog_revision") != scope.revision()
                       for report in (prior, verification))):
            raise HTTPException(409, "调查、复测或服务目录版本不一致，暂无法导出。")
        original = (item["result_id"], item["verification_id"], item["changed_at"])

        def permit(db, current_catalog):
            latest = scope_for(current_catalog, scope.id)
            if not latest or latest.revision() != scope.revision() or not latest.can_export_replay(identity):
                return False
            row = db.execute("SELECT data FROM team_event WHERE id=? AND scope=? AND lease IS NULL",
                             (identifier, scope.id)).fetchone()
            if not row:
                return False
            event = json.loads(row[0])
            return (event["state"] in ("complete", "closed")
                    and (event.get("result_id"), event.get("verification_id"), event.get("changed_at")) == original)

        def authorize(current_catalog):
            with closing(self.store.connect()) as db:
                return permit(db, current_catalog)

        if not REPLAY_EXPORT_WORKERS.acquire(blocking=False):
            raise HTTPException(429, "正在采集另一份试点样本，请稍后重试。")
        try:
            result = capture_replay(self.store, identity, scope, item, prior, verification, payload, authorize)
            with self.store.write(immediate=True) as db:
                live_catalog = load_catalog()
                if not live_catalog or not permit(db, live_catalog):
                    raise PermissionError("导出权限或事件证据已变化，请重新打开事件。")
                self.audit(db, identifier, identity.subject, "replay_exported:" + payload.case_id)
            return result
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error).splitlines()[0]) from error
        finally:
            REPLAY_EXPORT_WORKERS.release()

    def requeue_interrupted(self, db, item, now, *, cause="lease_expired"):
        previous_state = item["state"]
        stopping = cause == "worker_shutdown"
        recoveries = item.get("lease_recoveries", 0) + int(not stopping)
        message = {"worker_shutdown": "服务停止时已保留取证进度。",
                   "worker_dispatch_failed": "后台任务未能启动，已保留取证进度。",
                   "lease_expired": "上一次后台调查任务已中断，已保留取证进度。"}[cause]
        if previous_state == "pausing":
            status = paused_state(item)
            reason = "worker_paused"
        elif not stopping and recoveries > MAX_LEASE_RECOVERIES:
            retry = item.get("retry") if previous_state == "retrying" else None
            status = retry["return_state"] if retry else "failed"
            reason = "worker_exhausted"
            message = "后台任务连续中断，已保存现有证据。值班员可核对数据源后继续或重试单项。"
            if retry:
                item["last_retry"] = {"at": now, "evidence_id": retry["evidence_id"], "outcome": "failed"}
                item["retry"] = None
            if previous_state == "verifying":
                item["resume_work"] = "verify"
        else:
            status = {"verifying": "verify_queued", "retrying": "retry_queued"}.get(previous_state, "queued")
            reason = "worker_requeued"
        task = TASK_NAMES.get(previous_state, item.get("resume_work") or "investigate")
        item.update(state=status, updated=now, message=message, lease_recoveries=recoveries,
                    task_issue={"reason": reason, "task": task, "at": now})
        for flow_id, in db.execute(
            "UPDATE live_flow SET state='中断', updated=? WHERE state='进行中' "
            "AND id IN (SELECT value FROM json_each(?)) RETURNING id",
            (now, json.dumps(item["flow_ids"])),
        ).fetchall():
            self.store.write_flow_event(db, flow_id, {"role": "值班台", "operation": "worker_interrupted",
                                                    "phase": "服务停止" if stopping else "后台任务中断",
                                                    "detail": message, "scope": item["scope"], "flow_id": flow_id})
        self.save(db, item)
        self.audit(db, item["id"], "worker", cause)

    def return_worker_jobs(self, leases, *, cause="worker_shutdown"):
        if not leases:
            return
        with self.store.write(immediate=True) as db:
            now = time()
            for lease, identifier in leases:
                row = db.execute("SELECT data FROM team_event WHERE id=? AND lease=?", (identifier, lease)).fetchone()
                if row:
                    self.requeue_interrupted(db, json.loads(row[0]), now, cause=cause)

    def claim(self):
        with self.store.write(immediate=True) as db:
            now = time()
            stale = db.execute("SELECT data FROM team_event WHERE lease_until<=?", (now,)).fetchall()
            for raw, in stale:
                self.requeue_interrupted(db, json.loads(raw), now)
            # Slot counts and leasing share the same write transaction.
            row = db.execute(
                "WITH active AS (SELECT scope,COUNT(*) AS workers FROM team_event WHERE lease_until>? GROUP BY scope) "
                "SELECT queued.data FROM team_event AS queued LEFT JOIN active USING(scope) "
                "WHERE queued.state IN ('queued','verify_queued','retry_queued') AND COALESCE(active.workers,0)<? "
                "ORDER BY COALESCE(active.workers,0),json_extract(queued.data,'$.updated'),queued.created,queued.id LIMIT 1",
                (now, TEAM_SCOPE_WORKERS),
            ).fetchone()
            if not row:
                return None
            item = json.loads(row[0])
            lease = uuid4().hex
            if item["state"] == "verify_queued" and not item.get("verification_run"):
                item.update(verification_run=uuid4().hex, verification_anchor=int(now * 1000) / 1000)
            if (item["state"] == "queued" and item.get("investigation_episode_at") is None
                    and not item.get("checkpoint") and not item.get("continuation")):
                item["investigation_episode_at"] = item.get("alert_episode_changed_at", 0)
            item.update(state={"verify_queued": "verifying", "retry_queued": "retrying"}.get(item["state"], "running"), updated=now)
            self.save(db, item, lease=lease)
            return item, lease

    def renew_lease(self, identifier, lease):
        with self.store.write(immediate=True) as db:
            now = time()
            updated = db.execute("UPDATE team_event SET lease_until=? WHERE id=? AND lease=? AND lease_until>?",
                                 (now + LEASE_SECONDS, identifier, lease, now))
            return bool(updated.rowcount)

    def keep_lease(self, identifier, lease, done):
        while not done.wait(LEASE_HEARTBEAT_SECONDS):
            try:
                if not self.renew_lease(identifier, lease):
                    return
            except OperationalError:
                LOGGER.warning("Could not renew a team investigation lease; will retry while it is still valid.")

    def execute_leased(self, item, lease):
        # A remote query or model call can outlast an individual lease renewal interval.
        done = Event()
        heartbeat = Thread(target=self.keep_lease, args=(item["id"], lease, done), daemon=True,
                           name="opsdesk-team-lease")
        heartbeat.start()
        try:
            self.execute(item, lease)
        finally:
            done.set()

    def progress(self, identifier, lease, changes=None, *, finish=False, usable_evidence=False, issue=None):
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM team_event WHERE id=? AND lease=? AND lease_until>?",
                             (identifier, lease, time())).fetchone()
            if not row:
                raise LostLease()
            current = json.loads(row[0])
            current.update(changes(current) if callable(changes) else changes or {}, updated=time())
            first = usable_evidence and "first_evidence_at" not in current
            if first:
                current["first_evidence_at"] = current["updated"]
            if issue:
                current["task_issue"] = issue
                self.audit(db, identifier, "worker", "worker_stopped:" + issue["reason"])
            self.save(db, current, lease=None if finish else lease)
        if first:
            observe_first_evidence(current)
        return current

    def execute(self, item, lease):
        identifier = item["id"]
        change = lambda fields=None, **options: self.progress(identifier, lease, fields, **options)

        def register_flow(db, flow_id):
            row = db.execute("SELECT data FROM team_event WHERE id=?", (identifier,)).fetchone()
            current = json.loads(row[0])
            current["flow_ids"].append(flow_id)
            current["updated"] = time()
            self.save(db, current, lease=lease)

        def check_window(current):
            if current["state"] == "pausing":
                raise FlowPaused()
            if item["state"] == "verifying":
                if investigation_outdated(current) or verification_outdated(current):
                    raise AlertWindowChanged()
            elif investigation_episode_advanced(current):
                raise AlertWindowChanged()

        def checkpoint(run_id):
            check_window(change({"checkpoint": run_id}))

        def investigation_finished(result):
            def complete(current):
                changes = {"state": "complete", "message": "", "checkpoint": None, "result_id": result["id"], "task_issue": None}
                pending = current.get("continuation")
                if not pending:
                    return changes
                if pending["from"] != result.get("continued_from") or current.get("result_id") != pending["from"]:
                    raise ValueError("原调查已变化，请重新选择补查。")
                changes["continuation"] = None
                if result.get("new_queries") == 0:
                    changes.update(result_id=current["result_id"],
                                   message="原窗口中的候选查询均已取证。可重试缺测指标，或调整调查窗口。")
                    return changes
                previous = {**current, "flow_ids": pending["flow_ids"], "state": pending["state"]}
                archived = archive_attempt(previous, uuid4().hex, "continuation", time())
                return {**changes, **RESET_VERIFICATION, "history": [*current.get("history", []), archived]}

            change(complete, finish=True)

        samples = dict(item.get("verification_samples") or {})

        def sample_control(row=None):
            if row is not None:
                samples[row["id"]] = row
                change({"verification_samples": samples})
            else:
                check_window(change())

        def display(event):
            change(usable_evidence=usable_metric_event(event))

        def record_evidence(db, event, seq, written_at):
            db.execute("INSERT INTO team_render_expected(evidence_seq,written_at) SELECT ?, ? WHERE EXISTS "
                       "(SELECT 1 FROM team_progress_watch WHERE event=? AND expires_at>?)",
                       (seq, written_at, identifier, written_at))
            if usable_metric_event(event):
                row = db.execute("UPDATE team_event SET data=json_set(data,'$.first_evidence_at',?) "
                                 "WHERE id=? AND lease=? AND json_extract(data,'$.first_evidence_at') IS NULL RETURNING data",
                                 (time(), identifier, lease)).fetchone()
                if row:
                    return partial(observe_first_evidence, json.loads(row[0]))

        def authorized(catalog):
            with closing(self.store.connect()) as db:
                has_lease = self.valid_lease(db, identifier, lease)
            return has_lease and task_access_issue(item, catalog) is None

        def write_guard(db):
            if not self.valid_lease(db, identifier, lease):
                raise LostLease()

        def finish_guard(db):
            write_guard(db)
            raw, = db.execute("SELECT data FROM team_event WHERE id=?", (identifier,)).fetchone()
            check_window(json.loads(raw))

        def prepare_investigation(current):
            if current["state"] == "pausing":
                raise FlowPaused()
            if (current.get("alert_episode_changed_at") and not (
                    current["flow_ids"] or current.get("history") or current.get("checkpoint") or current.get("result_id"))):
                readable_end = math.floor((time() - scope.metric_lag_seconds()) * 1000) / 1000
                if readable_end < latest_alert_window_end(current):
                    raise AlertWindowChanged()
                return {"anchor": latest_alert_anchor(current, readable_end),
                        "investigation_episode_at": current["alert_episode_changed_at"]}
            check_window(current)
            return {}

        loading_catalog = True
        try:
            catalog = load_catalog()
            loading_catalog = False
            scope = scope_for(catalog, item["scope"]) if catalog else None
            if not scope or scope.revision() != item["scope_revision"]:
                raise PermissionError("服务范围或验收配置已变化，暂无法沿用原取证范围。")
            actor = item.get("actor")
            identity = (Identity(actor["subject"], frozenset(actor["groups"]), actor["expires_at"]) if actor else
                        Identity("receiver:" + item["receiver"], frozenset(scope.groups), time() + 3600))
            if not authorized(catalog):
                raise PermissionError("告警配置已变化或事件操作权限已失效，暂无法取证。")
            if item["state"] == "retrying":
                if change()["state"] == "pausing":
                    raise FlowPaused()
                self.execute_retry(item, lease, identity, scope, display, authorized, register_flow, write_guard,
                                   record_evidence)
                return
            if item["state"] == "running":
                item = change(prepare_investigation)
            pending = item.get("continuation")
            source = self.store.get_run(pending["from"]) if pending else None
            if pending and (not source or item.get("result_id") != source["id"]):
                raise ValueError("补查缺少对应的原始报告。")
            if item["state"] == "verifying":
                sample_control()
                verification = self.store.get_run(item["verification_run"])
                if verification and verification.get("recovery_of") == item["result_id"] and (
                        verification.get("pilot_scope"), verification.get("catalog_revision")) == (scope.id, scope.revision()):
                    if not identity.can_access(scope):
                        raise PermissionError("目标服务权限已失效。")
                    prior = self.store.get_run(item["result_id"])
                    require_report_metric_sources(scope, prior)
                    if verification.get("recovery_status") == "recovered":
                        confirm_recovery(scope, prior, verification, item["changed_at"], measurements,
                                         saved_samples=samples)
                    change({"state": "complete", "message": "", "verification_id": verification["id"], "resume_work": None,
                            "recovery_status": verification["recovery_status"], "task_issue": None}, finish=True)
                    return
                payload = PilotRequest(service=scope.id, verify_run=item["result_id"], changed_at=iso(item["changed_at"]),
                                       at=iso(item["verification_anchor"]), model=False)
            elif item.get("checkpoint") and self.store.get_inquiry(item["checkpoint"]):
                payload = PilotRequest(service=scope.id, resume_run=item["checkpoint"], model=item["model"])
            else:
                completed = self.store.get_run(item["checkpoint"]) if item.get("checkpoint") else None
                if completed and completed.get("pilot_scope") == scope.id and completed.get("catalog_revision") == scope.revision():
                    if not identity.can_access(scope):
                        raise PermissionError("目标服务权限已失效。")
                    investigation_finished(completed)
                    return
                focus = pending["focus"] if pending else ""
                question = item["question"][:400] + "。值班员请优先核查 · " + focus if focus else item["question"]
                if item.get("alert_episode_changed_at") and not investigation_outdated(item):
                    question = question[:400] + "。同一事件收到新的告警触发，请核对本窗口的实例影响范围与证据。"
                payload = PilotRequest(service=scope.id, question=question, at=iso(item["anchor"]),
                                       window=item["window"], baseline_offset=item["baseline_offset"], model=item["model"])
            scope, prior = resolve_request(catalog, identity, payload, self.store, operator_required=bool(actor))
            result = run_pilot(payload, identity, scope, prior, self.store, display, watch_event=True,
                               checkpoint_control=checkpoint, authorize_event=authorized, register_flow=register_flow,
                               write_guard=write_guard, finish_guard=finish_guard, verification_run=item.get("verification_run"),
                               sample_control=sample_control if payload.verify_run else None, saved_samples=samples,
                               on_evidence_write=record_evidence,
                               continued_from=source,
                               alert_title=item["title"] if item.get("receiver") else None)
            if payload.verify_run:
                require_report_metric_sources(scope, result)
                change({"state": "complete", "message": "", "verification_id": result["id"],
                        "recovery_status": result["recovery_status"], "resume_work": None, "task_issue": None}, finish=True)
            else:
                investigation_finished(result)
        except FlowPaused as error:
            issue = ({"reason": "alert_window_changed", "task": TASK_NAMES.get(item["state"], "investigate"), "at": time()}
                     if isinstance(error, AlertWindowChanged) else None)
            try:
                change(lambda current: {"state": paused_state(current), "handoff": False,
                                        "resume_work": "verify" if item["state"] == "verifying" else current.get("resume_work")},
                       finish=True, issue=issue)
            except LostLease:
                pass
        except LostLease:
            return
        except Exception as error:
            if not isinstance(error, (ValueError, PermissionError)):
                LOGGER.exception("Team investigation failed")
            try:
                message = redact(str(error))[:500] if isinstance(error, (ValueError, PermissionError)) else "后台调查中断，已保存可用证据。"
                if loading_catalog and isinstance(error, (OSError, ValueError, OperationalError)):
                    reason = "catalog_unavailable"
                    message = TASK_ACCESS_MESSAGES[reason]
                elif isinstance(error, RecordedSourcesChanged):
                    reason = "source_changed"
                elif isinstance(error, MetricSourcesUnavailable):
                    reason = "source_unavailable"
                elif isinstance(error, PermissionError):
                    try:
                        reason = task_access_issue(item, load_catalog()) or "workflow_failed"
                        message = TASK_ACCESS_MESSAGES.get(reason, "后台取证无法继续，已保存可用证据。")
                    except (OSError, ValueError, OperationalError):
                        reason = "catalog_unavailable"
                        message = TASK_ACCESS_MESSAGES[reason]
                else:
                    reason = "workflow_failed"
                issue = {"reason": reason, "task": TASK_NAMES.get(item["state"], "investigate"), "at": time()}
                if item["state"] == "retrying":
                    failed = {"message": message, "retry": None, "resume_work": None, "handoff": False,
                              "last_retry": {"at": time(), "evidence_id": item["retry"]["evidence_id"], "outcome": "failed"}}
                    change(lambda current: {**failed, "state": paused_state(current) if current["state"] == "pausing"
                                            else item["retry"]["return_state"]}, finish=True, issue=issue)
                else:
                    change(lambda current: {"state": paused_state(current) if current["state"] == "pausing" else "failed",
                                            "handoff": False, "message": message,
                                            "resume_work": "verify" if item["state"] == "verifying" else None}, finish=True, issue=issue)
            except LostLease:
                pass

    @staticmethod
    def valid_lease(db, identifier, lease):
        return db.execute("SELECT 1 FROM team_event WHERE id=? AND lease=? AND lease_until>?",
                          (identifier, lease, time())).fetchone() is not None

    def execute_retry(self, item, lease, identity, scope, display, authorized, register_flow, write_guard,
                      on_evidence_write):
        request = item["retry"]
        evidence_id = request["evidence_id"]
        with closing(self.store.connect()) as db:
            meta, context, state, original = lookup_retry(db, item, evidence_id)
        if any(request[key] != value for key, value in meta.items()):
            raise ValueError("原调查进度已变化，请刷新事件后重新选择证据。")
        window = context["window"] if meta["kind"] == "checkpoint" else context["window_seconds"]
        offset = context["offset"] if meta["kind"] == "checkpoint" else context["baseline_offset_seconds"]
        endpoint = context["url"] if meta["kind"] == "checkpoint" else context["prometheus_url"]
        if (original["end"] != context["anchor"] or original["baseline_end"] != context["anchor"] - offset):
            raise ValueError("证据与原调查时间窗不一致。")
        fresh = retry_pilot_probe(identity, scope, self.store, display, original=original, window=window, offset=offset,
                                  endpoint=endpoint, authorize_event=authorized, register_flow=register_flow,
                                  write_guard=write_guard, on_evidence_write=on_evidence_write,
                                  expected_routes=context.get("metric_routes"))
        catalog = load_catalog()
        current_scope = scope_for(catalog, scope.id) if catalog else None
        if (not current_scope or current_scope.revision() != scope.revision()
                or not identity.can_access(current_scope) or not authorized(catalog)):
            raise PermissionError("取证权限或范围已变化。")
        merged = merge_row(original, fresh)
        usable = merged is not original and original.get("current") is None and usable_metric(fresh)
        retry_event = {"role": "取证员", "operation": "read_ops_probe_retry", "detail": merged["detail"],
                       "scope": scope.id, "records": [merged]}
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT data FROM team_event WHERE id=? AND lease=? AND lease_until>?",
                               (item["id"], lease, time())).fetchone()
            if not saved:
                raise LostLease()
            current = json.loads(saved[0])
            latest, _, _, _ = lookup_retry(db, current, evidence_id)
            if latest != meta:
                raise ValueError("取证记录已被其他调查更新，原证据已保留。")
            if merged is not original:
                rows = [merged if row["id"] == evidence_id else row for row in state["evidence"]]
                if meta["kind"] == "checkpoint":
                    state.update(evidence=rows, trace=[*state["trace"], retry_event])
                    db.execute("UPDATE inquiry_checkpoint SET state=?,revision=revision+1 WHERE id=? AND revision=?",
                               (json.dumps(state, ensure_ascii=False), meta["ref"], meta["revision"]))
                else:
                    state["runbooks"] = [book for book in state["runbooks"] if self.knowledge.current(book, scope.id, db)]
                    revision = refresh_ops_report(state, rows, scope, retry_event)
                    db.execute("INSERT INTO runs(id,case_id,result) VALUES (?,?,?)",
                               (revision["id"], "ops:" + scope.id, json.dumps(revision, ensure_ascii=False)))
                    prior = {**current, "flow_ids": item["flow_ids"], "state": request["return_state"]}
                    current.setdefault("history", []).append(archive_attempt(prior, uuid4().hex, "retry", time()))
                    current.update(result_id=revision["id"], verification_id=None, recovery_status=None)
            state_after_retry = paused_state(current) if current["state"] == "pausing" else request["return_state"]
            current.update(state=state_after_retry, retry=None, resume_work=None, handoff=False, updated=time(), task_issue=None,
                           message="单项重试已补齐证据。" if merged is not original else "单项重试仍未取得缺失数据。",
                           last_retry={"at": time(), "evidence_id": evidence_id,
                                       "outcome": "updated" if merged is not original else "missing",
                                       "status": fresh.get("read_status", {}),
                                       "instance_status": fresh.get("instance_read_status", {}),
                                       "instance_sample_status": fresh.get("instance_sample_status", {})})
            first = usable and "first_evidence_at" not in current
            if first:
                current["first_evidence_at"] = current["updated"]
            self.save(db, current)
            self.audit(db, item["id"], identity.subject, "retry_probe_updated" if merged is not original else "retry_probe_missing")
        if first:
            observe_first_evidence(current)

    def worker(self, stop, report):
        active = {}
        lock = Lock()

        def execute(item, lease):
            try:
                self.execute_leased(item, lease)
            finally:
                with lock:
                    active.pop(lease, None)
                WORKERS.release()

        try:
            while not stop.is_set():
                status = "busy"
                if WORKERS.acquire(blocking=False):
                    job = None
                    try:
                        job = self.claim()
                        if job:
                            item, lease = job
                            with lock:
                                active[lease] = item["id"]
                            if stop.is_set():
                                WORKERS.release()
                                break
                            Thread(target=execute, args=job, daemon=True, name="opsdesk-team-event").start()
                        status = "dispatching" if job else "idle"
                    except Exception:
                        status = "claim_failed"
                        LOGGER.exception("Could not dispatch a team investigation")
                    if status != "dispatching":
                        WORKERS.release()
                    if status == "claim_failed" and job:
                        try:
                            self.return_worker_jobs(((lease, item["id"]),), cause="worker_dispatch_failed")
                        except OperationalError:
                            LOGGER.exception("Could not return an undispatched team investigation lease")
                        finally:
                            with lock:
                                active.pop(lease, None)
                report(status)
                if status != "dispatching":
                    stop.wait(0.5)
        finally:
            with lock:
                remaining = tuple(active.items())
            try:
                self.return_worker_jobs(remaining)
            except OperationalError:
                LOGGER.exception("Could not return team investigations on shutdown; lease expiration remains available")


def create_team_router(store, access):
    desk = TeamDesk(store)

    def receiver_revisions(catalog, scope, identity):
        return {receiver.id: delivery_versions(receiver, scope.id) for receiver in catalog.alert_receivers
                if can_check_receiver(scope, receiver, identity)}

    def load_intake(catalog, scope, identity):
        signature = intake_signature(scope)
        revisions = receiver_revisions(catalog, scope, identity)
        with closing(store.connect()) as db:
            db.execute("BEGIN")
            record = current_onboarding(db, identity.subject)
            attempt = record if check_belongs_to_attempt(record, scope.id, signature, revisions, time(), None) else None
            return saved_intake_check(db, scope.id, signature, attempt=attempt), attempt["id"] if attempt else None

    @asynccontextmanager
    async def lifespan(app):
        stop = Event()
        thread = None
        app.state.team_queue = None
        if os.getenv("TRIAGE_CATALOG"):
            progress = QueueProgress()
            thread = Thread(target=desk.worker, args=(stop, progress.record), daemon=True, name="opsdesk-team-queue")
            app.state.team_queue = (thread, progress)
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if thread is not None:
                await run_in_threadpool(thread.join, TEAM_QUEUE_SHUTDOWN_SECONDS)
                if thread.is_alive():
                    LOGGER.warning("Team queue did not finish shutdown before its deadline; outstanding leases can expire")
            app.state.team_queue = None

    router = APIRouter(prefix="/api/team", lifespan=lifespan)

    @router.post("/receivers/{identifier}/webhook")
    async def receive(identifier: str, request: Request):
        started = perf_counter()
        catalog = await run_in_threadpool(load_catalog)
        if not catalog:
            raise HTTPException(404)
        receiver = receiver_for(catalog, identifier)
        watch_id = request.query_params.get("intake_watch")
        watch = await run_in_threadpool(lookup_watch, store, receiver, watch_id) if watch_id is not None else None
        if watch_id is not None and not watch:
            raise HTTPException(404, "投递观察已过期或不可用。请在监控接入页重新开始。")

        async def finish_test(state, matched=0):
            if not await run_in_threadpool(record_watch, store, watch, state, matched):
                raise HTTPException(404, "投递观察已过期或不可用。请在监控接入页重新开始。")
            ALERT_OUTCOMES.labels(receiver.provider, "intake_watch_" + state).inc()
        scheme, _, provided = request.headers.get("authorization", "").partition(" ")
        expected = os.getenv(receiver.token_env, "") if receiver else ""
        if not expected or scheme.lower() != "bearer" or not compare_digest(provided.encode(), expected.encode()):
            if watch:
                await finish_test("auth_rejected" if expected else "auth_unconfigured")
            if receiver:
                ALERT_OUTCOMES.labels(receiver.provider, "auth_rejected").inc()
            raise HTTPException(401, "告警接入认证失败。")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 256_000:
                if watch:
                    await finish_test("body_too_large")
                else:
                    await run_in_threadpool(desk.receiver_rejected, receiver, "body_too_large")
                raise HTTPException(413, "告警体过大。")
        try:
            envelope = json.loads(body)
            if not isinstance(envelope, dict):
                raise ValueError()
        except (ValueError, UnicodeError, RecursionError) as error:
            if watch:
                await finish_test("invalid_json")
            else:
                await run_in_threadpool(desk.receiver_rejected, receiver, "invalid_json")
            raise HTTPException(422, "告警请求体须是 JSON 对象。") from error
        if watch:
            state, matched = await run_in_threadpool(observe_payload, receiver, watch, envelope)
            await finish_test(state, matched)
            if state != "matched":
                raise HTTPException(422, "测试投递未通过，请在监控接入页查看本次观察结果。")
            return {"status": "matched", "matched": matched}
        try:
            receipt = await run_in_threadpool(desk.receive, catalog, receiver, envelope)
        except HTTPException as error:
            if error.status_code == 422:
                await run_in_threadpool(desk.receiver_rejected, receiver, "invalid_envelope")
            raise
        ALERT_ACK.labels(receiver.provider).observe(perf_counter() - started)
        for outcome in ("matched", "pending", "duplicate", "grouped", "invalid", "resolved", "test"):
            ALERT_OUTCOMES.labels(receiver.provider, outcome).inc(receipt[outcome])
        if receipt["truncated"]:
            ALERT_OUTCOMES.labels(receiver.provider, "source_truncated").inc(receipt["truncated"])
        return receipt

    def team_access(request: Request, context=Depends(access)):
        if not context[0]:
            raise HTTPException(404)
        origin = request.headers.get("origin")
        if origin is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
            allowed = os.environ.get("TRIAGE_PUBLIC_ORIGIN") or f"{request.url.scheme}://{request.url.netloc}"
            if origin.rstrip("/") != allowed.rstrip("/"):
                raise HTTPException(403, "团队操作必须来自同一工作区。")
        check_session_identity(request.headers.get("X-OpsDesk-Session"), context[1])
        return context

    router.include_router(create_team_knowledge_router(desk.knowledge, team_access))
    router.include_router(create_enrollment_router(team_access))

    @router.get("/session")
    def session(response: Response, context=Depends(team_access)):
        catalog, identity = context
        response.headers["Cache-Control"] = "private, no-store"
        access_key = identity_access_key(identity)
        grants = []
        readable = set()
        for scope in catalog.services:
            if not identity.can_access(scope):
                continue
            readable.add(scope.id)
            grants.append(f"read:{scope.id}")
            if scope.can_operate(identity):
                grants.append(f"operate:{scope.id}")
            if scope.can_edit_knowledge(identity):
                grants.append(f"knowledge:{scope.id}")
            if scope.can_export_replay(identity):
                grants.append(f"replay:{scope.id}")
        for receiver in catalog.alert_receivers:
            if identity.groups & receiver.review_groups:
                grants.append(f"review:{receiver.id}")
                grants.extend(f"review_scope:{receiver.id}:{scope_id}" for scope_id in
                              readable.intersection(route.scope for route in receiver.routes))
        for profile in authorized_profiles(catalog, identity).values():
            grants.extend(f"enroll:{profile.id}:{target}" for target in profile.targets)
        return {"authenticated": True, "expires_at": identity.expires_at, "access_key": access_key,
                "grants": sorted(grants)}

    @router.get("/events")
    def events(context=Depends(team_access)):
        return desk.rows(*context)

    @router.get("/events/queue")
    def event_queue(mode: Literal["open", "mine", "handoff", "closed"] = "open",
                    service: str | None = Query(default=None, min_length=1, max_length=200),
                    before: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$"),
                    limit: int = Query(default=50, ge=1, le=100), context=Depends(team_access)):
        return desk.queue(*context, mode, service, before, limit)

    @router.get("/events/unassigned")
    def unassigned(before: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$"),
                   limit: int = Query(default=50, ge=1, le=100), context=Depends(team_access)):
        return desk.unassigned(*context, before, limit)

    @router.get("/receivers")
    def receivers(context=Depends(team_access)):
        allowed = reviewable_receivers(*context)
        snapshots = desk.receiver_snapshots(allowed)
        return [{"id": item.id, "provider": item.provider, "provider_name": ALERTS[item.provider][0],
                 "format": "mapping" if item.mapping is not None else ALERTS[item.provider][2],
                 "scope_labels": item.scope_labels, "overlaps": count_route_overlaps(item),
                 "auto_investigate": item.auto_investigate, **snapshots[item.id]}
                for item in allowed]

    @router.post("/receivers/{identifier}/preview")
    def preview(identifier: str, payload: RoutePreview, context=Depends(team_access)):
        catalog, identity = context
        receiver = receiver_for(catalog, identifier)
        if not receiver or not (identity.groups & receiver.review_groups):
            raise HTTPException(404, "接收器不存在或当前身份无权查看。")
        if len(payload.envelope.encode("utf-8", errors="replace")) > 256_000:
            raise HTTPException(413, "告警体过大。")
        try:
            envelope = json.loads(payload.envelope)
        except (ValueError, RecursionError) as error:
            raise HTTPException(422, "告警请求体须是 JSON 对象。") from error
        try:
            alerts, truncated = native_batch(receiver, envelope)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        checked_at = time()
        visible = {scope.id: service_summary(scope) for scope in catalog.services if identity.can_access(scope)}
        results = []
        for index, alert in enumerate(alerts, 1):
            phase = alert_status(alert, checked_at)
            state, target = (phase, None) if phase == "invalid" else (
                route_alert(receiver, routing_labels(receiver, alert["labels"])))
            results.append({"index": index, "status": "test" if phase == "test" else state, "phase": phase,
                            "service": visible.get(target), **({"test_route": state} if phase == "test" else {}),
                            "would_queue": bool(target and receiver.auto_investigate and phase == "firing")})
        return {"alerts": results, "checked_at": checked_at, "truncated": truncated}

    @router.post("/events")
    def manual(payload: ManualEvent, context=Depends(team_access)):
        try:
            return desk.create_manual(payload, *context)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post("/coverage")
    def coverage(payload: CoverageRequest, context=Depends(team_access)):
        catalog, identity = context
        scope = scope_for(catalog, payload.service)
        if not scope or not identity.can_access(scope):
            raise HTTPException(404, "服务不存在或当前身份无权访问。")
        if not scope.can_operate(identity):
            raise HTTPException(403, "当前账号需要此服务的事件操作权限才能检查数据源。")
        if payload.onboarding and (payload.at or payload.window or payload.baseline_offset):
            raise HTTPException(422, "接入进度使用服务默认窗口和当前读数。")
        if payload.retry_failed and not payload.onboarding:
            raise HTTPException(422, "仅可补查先前保存的接入检查。")
        selections = sum(value is not None for value in (payload.retry_probe, payload.retry_source, payload.retry_target))
        if selections > 1:
            raise HTTPException(422, "一次单项补查请选择一个指标、指标目标或辅助数据源。")
        if selections and (not payload.retry_failed or payload.retry_checked_at is None):
            raise HTTPException(422, "单项补查需要上次检查时间。")
        if payload.retry_checked_at is not None and not payload.retry_failed:
            raise HTTPException(422, "上次检查时间只能用于补查。")
        if not COVERAGE_WORKERS.acquire(blocking=False):
            raise HTTPException(429, "接入检查已达并发上限，请稍后重试。")
        try:
            defaults = scope.alert_investigation or AlertInvestigation()
            window = payload.window or defaults.window
            offset = payload.baseline_offset or defaults.baseline_offset
            AlertInvestigation(window=window, baseline_offset=offset)
            previous, retry_attempt = load_intake(catalog, scope, identity) if payload.retry_failed else (None, None)
            if payload.retry_failed and not previous:
                raise ValueError("没有适用于当前服务配置的检查记录，请使用新窗口检查。")
            if previous and intake_source_issue(previous, current_intake_source_revision(scope)):
                raise HTTPException(409, "上次读数无法核对为当前指标来源，请使用新窗口检查。")
            if payload.retry_checked_at is not None and payload.retry_checked_at != previous["checked_at"]:
                raise HTTPException(409, "已有更新的接入检查。请查看最新结果后再补查此项。")
            anchor = previous["current"][1] if previous else requested_time(payload.at)
            reading_started = time()
            result = (team_coverage(store, identity, scope, window, offset, anchor, previous=previous,
                                    retry_probe=payload.retry_probe, retry_source=payload.retry_source,
                                    retry_target=payload.retry_target)
                      if previous else team_coverage(store, identity, scope, window, offset, anchor))
            current = load_catalog()
            current_scope = scope_for(current, scope.id) if current else None
            if not current_scope or current_scope.revision() != scope.revision() or not current_scope.can_operate(identity):
                raise PermissionError("服务范围或权限已变化，请刷新后检查。")
            coverage_attempt = None
            if payload.onboarding:
                signature = intake_signature(scope)
                if signature != intake_signature(current_scope):
                    raise ValueError("接入检查窗口已变化，请刷新后重新查询。")
                source_revision = current_intake_source_revision(current_scope)
                if intake_source_issue(result, source_revision):
                    raise HTTPException(409, "本次读数无法核对为当前指标来源，请使用新窗口检查。")
                result = {**result, "intake_revision": signature, "coverage_source_revision": source_revision, "checked_from_at":
                          previous.get("checked_from_at", previous["checked_at"]) if previous else reading_started}
                revisions = receiver_revisions(current, current_scope, identity)
                with store.write(immediate=True) as db:
                    attempt = current_onboarding(db, identity.subject)
                    matches_attempt = check_belongs_to_attempt(attempt, scope.id, signature, revisions,
                                                               result["checked_from_at"], previous)
                    if retry_attempt and (not matches_attempt or attempt["id"] != retry_attempt):
                        raise HTTPException(409, "本轮接入记录已变更，请核对当前绑定后继续。")
                    if matches_attempt:
                        latest = saved_intake_check(db, scope.id, signature, attempt=attempt)
                        if (previous and (not latest or latest["checked_at"] != previous["checked_at"])
                                or latest and latest["current"][1] > result["current"][1]):
                            raise HTTPException(409, "本轮接入已有更新的检查，请查看最新结果后继续。")
                    document = json.dumps({**result, "_onboarding_record": attempt["id"] if matches_attempt else None},
                                          ensure_ascii=False)
                    if previous:
                        updated = db.execute("UPDATE team_intake_coverage SET data=? WHERE scope=? AND signature=? "
                                             "AND anchor=? AND json_extract(data,'$.checked_at')=?",
                                             (document, scope.id, signature, anchor, previous["checked_at"]))
                        if not updated.rowcount and not matches_attempt:
                            raise HTTPException(409, "已有更新的接入检查。请刷新页面后补查最新结果。")
                    else:
                        updated = db.execute("INSERT INTO team_intake_coverage VALUES (?,?,?,?) "
                                             "ON CONFLICT(scope) DO UPDATE SET signature=excluded.signature,"
                                             "anchor=excluded.anchor,data=excluded.data "
                                             "WHERE excluded.signature<>team_intake_coverage.signature "
                                             "OR excluded.anchor>=team_intake_coverage.anchor",
                                             (scope.id, signature, result["current"][1], document))
                        if not updated.rowcount and not matches_attempt:
                            raise HTTPException(409, "已有更新的接入检查。请刷新页面查看最新结果。")
                    if matches_attempt:
                        note_data_check(db, attempt, result, document)
                        coverage_attempt = attempt["id"]
            return {**result, "coverage_attempt": coverage_attempt,
                    "alert_delivery": desk.delivery_coverage(current, identity, current_scope)}
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error).splitlines()[0]) from error
        finally:
            COVERAGE_WORKERS.release()

    @router.get("/intake-readiness")
    def intake_readiness(service: str = Query(min_length=1, max_length=200), context=Depends(team_access)):
        catalog, identity = context
        scope = scope_for(catalog, service)
        if not scope or not identity.can_access(scope):
            raise HTTPException(404, "服务不存在或当前身份无权访问。")
        native = scope.default_metrics().native
        can_operate = scope.can_operate(identity)
        check, attempt_id = load_intake(catalog, scope, identity) if can_operate else (None, None)
        source_revision = current_intake_source_revision(scope) if can_operate else None
        source_issue = intake_source_issue(check, source_revision) if check else None
        if source_issue:
            check = None
        elif check:
            check.pop("_onboarding_record", None)
        return {"service": service_summary(scope), "scope_revision": scope.revision(), "intake_revision": intake_signature(scope),
                "can_operate": can_operate, "coverage": check, "coverage_attempt": attempt_id,
                "coverage_source_revision": source_revision, "coverage_source_issue": source_issue,
                "metric_provider": native.provider if native else "prometheus",
                "delivery": desk.delivery_coverage(catalog, identity, scope, include_setup=True)}

    @router.post("/intake-watch")
    def begin_intake_watch(payload: IntakeWatch, context=Depends(team_access)):
        catalog, identity = context
        scope = scope_for(catalog, payload.service)
        if not scope or not identity.can_access(scope):
            raise HTTPException(404, "服务不存在或当前身份无权访问。")
        receiver = receiver_for(catalog, payload.receiver)
        if not can_check_receiver(scope, receiver, identity):
            raise HTTPException(404, "此服务没有当前账号可检查的接收器。")
        try:
            scope.require_operator(identity)
            return start_watch(store, scope, receiver, identity)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

    def public_onboarding(db, record, catalog, identity):
        if not record:
            return None
        visible = {key: record[key] for key in ("id", "started_at", "finished_at")}
        if not record["scope"]:
            return visible
        scope = scope_for(catalog, record["scope"])
        receiver = receiver_for(catalog, record["receiver"])
        if not scope or not scope.can_operate(identity) or not can_check_receiver(scope, receiver, identity):
            return {**visible, "binding_unavailable": True}
        revisions = delivery_versions(receiver, scope.id)
        current = record["revision"] in revisions and record["signature"] == intake_signature(scope)
        source_issue = None
        if current and record["finished_at"] is None and record["coverage_check"]:
            snapshot = saved_intake_check(db, scope.id, record["signature"], attempt=record)
            source_issue = intake_source_issue(snapshot, current_intake_source_revision(scope))
        return {**visible, **{key: record[key] for key in ("scope", "receiver", "event", "viewed_at")},
                "coverage_at": record["coverage_at"] if (record["finished_at"] is not None or current and not source_issue) else None,
                "coverage_check": record["coverage_check"] if current and not source_issue else None,
                "coverage_source_issue": source_issue,
                "within_target": record["finished_at"] - record["started_at"] <= ONBOARDING_TARGET_SECONDS
                if record["finished_at"] is not None else None,
                "binding_current": current,
                "next_formal_alert": next_formal_alert(db, record, scope.revision(), revisions) if current else None}

    @router.get("/onboarding-record")
    def get_onboarding_record(context=Depends(team_access)):
        catalog, identity = context
        with closing(store.connect()) as db:
            db.execute("BEGIN")
            return public_onboarding(db, current_onboarding(db, identity.subject), catalog, identity)

    @router.post("/onboarding-record")
    def update_onboarding_record(payload: OnboardingRequest, context=Depends(team_access)):
        catalog, identity = context
        with store.write(immediate=True) as db:
            if payload.action in ("start", "restart"):
                record = start_onboarding(db, identity.subject, payload.action == "restart")
            else:
                if not payload.attempt or not payload.service or not payload.receiver:
                    raise HTTPException(422, "请选择本轮记录、服务和接收器。")
                scope = scope_for(catalog, payload.service)
                receiver = receiver_for(catalog, payload.receiver)
                if not scope or not scope.can_operate(identity) or not can_check_receiver(scope, receiver, identity):
                    raise HTTPException(404, "当前账号无法为该服务和接收器记录接入。")
                try:
                    record = bind_onboarding(db, identity.subject, payload.attempt, scope.id, receiver.id,
                                             delivery_versions(receiver, scope.id), intake_signature(scope), only_unbound=payload.only_unbound)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
            return public_onboarding(db, record, catalog, identity)

    @router.get("/operations")
    def operations(request: Request, response: Response, context=Depends(team_access)):
        catalog, identity = context
        response.headers["Cache-Control"] = "private, no-store"
        stats = scoped_operations(store, {scope.id for scope in catalog.services if identity.can_access(scope)})
        allowed = reviewable_receivers(catalog, identity)
        snapshots = desk.receiver_snapshots(allowed, include_pending=True)
        receiver_health = [{"id": item.id, "provider_name": ALERTS[item.provider][0],
                            "credential_configured": bool(os.getenv(item.token_env)), **snapshots[item.id]}
                           for item in allowed]
        return {**stats, "queue_runner": team_queue_status(request.app), "receivers": receiver_health}

    @router.get("/trial/activity")
    def trial_activity(response: Response, days: Literal["7", "14"] = "14", service: str | None = Query(default=None, max_length=200),
                       export: bool = False, context=Depends(team_access)):
        catalog, identity = context
        scopes = {scope.id: scope.name for scope in catalog.services if scope.can_operate(identity)}
        if service is not None and service not in scopes:
            raise HTTPException(404, "当前账号没有该服务的事件操作权限。")
        response.headers["Cache-Control"] = "no-store"
        selected = {service} if service is not None else scopes.keys()
        if export:
            return scoped_trial_activity(store, selected, int(days), include_records=True)
        stats = scoped_trial_activity(store, selected, int(days))
        return {**stats, "services": [{"id": key, "name": name} for key, name in scopes.items()]}

    @router.get("/events/{identifier}")
    def detail(identifier: str, after: int | None = Query(default=None, ge=1, le=9_007_199_254_740_991),
               context=Depends(team_access)):
        return desk.detail(identifier, *context, after=after)

    @router.get("/events/{identifier}/history/{attempt_id}")
    def history(identifier: str, attempt_id: str, context=Depends(team_access)):
        return desk.detail(identifier, *context, attempt_id=attempt_id)

    @router.get("/events/{identifier}/audit")
    def event_audit(identifier: str, before: int | None = Query(default=None, ge=1, le=9_007_199_254_740_991),
                    context=Depends(team_access)):
        return desk.event_audit_page(identifier, *context, before)

    @router.get("/events/{identifier}/probe-audit")
    def event_probe_audit(identifier: str, before: int | None = Query(default=None, ge=1, le=9_007_199_254_740_991),
                          attempt: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$"), context=Depends(team_access)):
        return desk.event_probe_audit(identifier, *context, before, attempt)

    @router.post("/events/{identifier}/rendered")
    def rendered(identifier: str, payload: RenderReceipt, context=Depends(team_access)):
        return desk.record_rendered(identifier, payload, *context)

    @router.post("/events/{identifier}/progress-watch")
    def watch_progress(identifier: str, payload: ProgressWatch, context=Depends(team_access)):
        return desk.watch_progress(identifier, payload, *context)

    @router.post("/events/{identifier}/actions")
    def action(identifier: str, payload: EventAction, context=Depends(team_access)):
        try:
            return desk.action(identifier, payload, *context)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post("/events/{identifier}/assign")
    def assign(identifier: str, payload: AlertAssignment, context=Depends(team_access)):
        return desk.assign(identifier, payload, *context)

    @router.post("/events/{identifier}/experience")
    def experience(identifier: str, payload: ConfirmExperience | WithdrawExperience, context=Depends(team_access)):
        return desk.experience(identifier, payload, *context)

    @router.post("/events/{identifier}/trial-feedback")
    def trial_feedback(identifier: str, payload: TrialFeedback, context=Depends(team_access)):
        return desk.trial_feedback(identifier, payload, *context)

    @router.post("/events/{identifier}/replay-export")
    def replay_export(identifier: str, payload: ReplayExport, context=Depends(team_access)):
        return desk.export_replay(identifier, payload, *context)

    return router
