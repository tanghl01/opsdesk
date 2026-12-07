"""Human-reviewed operational experience linked to a verified team incident."""

import json
from contextlib import closing
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field

from .ops_catalog import PROBES
from .pilot import Config
from .redaction import redact
from .retrieval import retrieve, terms

GENERIC = set("告警 调查 故障 服务 出现 异常 处理 建议 检查 问题 核对 定位 分析 窗口 影响 症状 恢复 经验 相同 当前 同时 http https api".split())


class ConfirmExperience(Config):
    operation: Literal["confirm"]
    summary: str = Field(min_length=1, max_length=180)
    conditions: str = Field(min_length=1, max_length=350)
    note: str = Field(min_length=1, max_length=500)


class WithdrawExperience(Config):
    operation: Literal["withdraw"]
    experience_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    reason: str = Field(min_length=1, max_length=300)


def clean(text):
    value = redact(text).strip()
    if not value:
        raise HTTPException(422, "请填写可复用的症状、适用条件和实际处置，撤回时填写原因。")
    return value


def reports_for_confirmation(db, event, scope):
    if (event["state"] != "closed" or event.get("recovery_status") != "recovered"
            or event.get("scope_revision") != scope.revision()):
        return None
    ids = (event.get("result_id"), event.get("verification_id"))
    records = {key: json.loads(value) for key, value in db.execute(
        "SELECT id,result FROM runs WHERE id IN (?,?)", ids)}
    investigation, verification = (records.get(key) for key in ids)
    if not investigation or not verification or any(
            record.get("pilot_scope") != scope.id or record.get("catalog_revision") != scope.revision()
            for record in (investigation, verification)):
        return None
    rows = verification.get("evidence", [])
    if (verification.get("recovery_of") != ids[0] or verification.get("recovery_status") != "recovered"
            or len(rows) != len(scope.recovery) or {row["probe"] for row in rows} != {rule.probe for rule in scope.recovery}
            or any(row.get("passed") is not True or row.get("source") != scope.id for row in rows)):
        return None
    return investigation


def change_experience(db, event, scope, identity, payload):
    now = time()
    if payload.operation == "withdraw":
        updated = db.execute("UPDATE team_experience SET withdrawn_at=?,withdrawn_by=?,withdrawal_reason=? "
                             "WHERE id=? AND event_id=? AND scope=? AND withdrawn_at IS NULL",
                             (now, identity.subject, clean(payload.reason), payload.experience_id, event["id"], scope.id))
        if not updated.rowcount:
            raise HTTPException(409, "该版本已变化，请刷新事件后重试。")
        return
    investigation = reports_for_confirmation(db, event, scope)
    if investigation is None:
        raise HTTPException(409, "须有已关闭事件、当前服务配置下的达标复测及对应调查报告，才能确认经验。")
    if db.execute("SELECT 1 FROM team_experience WHERE event_id=? AND withdrawn_at IS NULL", (event["id"],)).fetchone():
        raise HTTPException(409, "该事件已有生效经验，撤回后可确认新版本。")
    citations = set(investigation.get("citations", ()))
    probes = [row["probe"] for row in investigation.get("evidence", ())
              if row["id"] in citations and row.get("probe") in PROBES and row.get("source") == scope.id]
    db.execute("INSERT INTO team_experience(id,event_id,scope,scope_revision,result_id,verification_id,confirmed_at,"
               "confirmed_by,summary,conditions,note,probes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (uuid4().hex, event["id"], scope.id, scope.revision(), event["result_id"], event["verification_id"],
                now, identity.subject, clean(payload.summary), clean(payload.conditions), clean(payload.note),
                json.dumps(list(dict.fromkeys(probes)))))


def experience_history(db, event_id, scope):
    revision_now = scope.revision()
    rows = db.execute("SELECT id,summary,conditions,note,confirmed_at,confirmed_by,withdrawn_at,withdrawn_by,"
                      "withdrawal_reason,scope_revision,result_id,verification_id FROM team_experience "
                      "WHERE event_id=? AND scope=? ORDER BY confirmed_at DESC", (event_id, scope.id))
    return [{"id": key, "summary": summary, "conditions": conditions, "note": note, "confirmed_at": at,
             "confirmed_by": actor, "withdrawn_at": withdrawn, "withdrawn_by": by,
             "withdrawal_reason": reason, "result_id": investigation, "verification_id": verification,
             "status": "withdrawn" if withdrawn is not None else "active" if revision == revision_now else "outdated"}
            for key, summary, conditions, note, at, actor, withdrawn, by, reason, revision, investigation, verification in rows]


def recall_experience(store, scope, question):
    with closing(store.connect()) as db:
        rows = db.execute(
            "SELECT id,event_id,summary,conditions,note,confirmed_at,confirmed_by,probes FROM team_experience "
            "WHERE scope=? AND scope_revision=? AND withdrawn_at IS NULL ORDER BY confirmed_at DESC, id",
            (scope.id, scope.revision()),
        ).fetchall()
    keywords = set(terms(question)) - GENERIC
    matches = []
    for key, event, summary, conditions, note, at, actor, probes in rows:
        hits = keywords & set(terms(summary + " " + conditions))
        if len(hits) < 2 and not any(term.isascii() and len(term) >= 3 for term in hits):
            continue
        matches.append({"id": key, "event_id": event, "summary": summary, "conditions": conditions, "note": note,
                        "confirmed_at": at, "confirmed_by": actor, "probes": json.loads(probes),
                        "title": summary, "tags": conditions, "body": conditions, "domain": "experience"})
    matched = retrieve(question, limit=3, operations=True, extra=matches, include_builtin=False)
    return [{key: entry[key] for key in ("id", "event_id", "summary", "conditions", "note", "confirmed_at",
                                         "confirmed_by", "probes")} for entry in matched]


def current_experience(store, scope, entries):
    ids = [item["id"] for item in entries]
    if not ids:
        return set()
    with closing(store.connect()) as db:
        return {identifier for identifier, in db.execute(
            "SELECT id FROM team_experience WHERE scope=? AND scope_revision=? AND withdrawn_at IS NULL "
            "AND id IN (SELECT value FROM json_each(?))", (scope.id, scope.revision(), json.dumps(ids)))}
