"""Summarize verified trial records without exporting incident text or credentials."""

import argparse
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path
from statistics import median
from time import time
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from .desk_sources import ALERTS
from .maintenance import read_only, stage_destination, verify_snapshot
from .pilot import Config
from .team_alerts import verification_outdated
from .team_trial import evidence_seconds


EventID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Code = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")]
ScopeID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+){3}$", max_length=200)]
TRIAL_DURATION_SECONDS = 14 * 86400
OPERATIONS = {"note", "verify", "close", "resume", "takeover", "alert_assigned", "alert_rule_assigned", "trial_feedback",
              "retry_probe_updated", "retry_probe_missing"}


class Onboarding(Config):
    started: AwareDatetime
    event: EventID


class Trial(Config):
    team: Code
    environment: Literal["lab", "external_reviewed"]
    start: AwareDatetime
    end: AwareDatetime
    scopes: set[ScopeID] = Field(min_length=1, max_length=40)
    snapshot: Path
    snapshot_sha256: Hash
    reviewer: Code | None = None
    reviewed_alerts: set[EventID] = Field(default_factory=set, max_length=2000)
    onboarding_unassisted: Onboarding | None = None
    followup_unassisted: EventID | None = None

    @model_validator(mode="after")
    def verify(self):
        if self.end <= self.start or self.end.timestamp() > time():
            raise ValueError("试用结束时间须晚于开始时间，且不能晚于当前。")
        if self.environment == "external_reviewed" and not self.reviewer:
            raise ValueError("真实外部试用须记录事件复核人。")
        return self


class CommercialRecord(Config):
    team: Code
    kind: Literal["signed_paid_order", "first_payment"]
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quote_reference: Code
    evidence_file: Path
    evidence_sha256: Hash
    reviewer: Code
    recorded_at: AwareDatetime


class Manifest(Config):
    trials: list[Trial] = Field(default_factory=list, max_length=20)
    commercial: list[CommercialRecord] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def verify(self):
        teams = {trial.team for trial in self.trials}
        if len(teams) != len(self.trials):
            raise ValueError("每个外部团队只填写一条试用记录。")
        if any(record.team not in teams for record in self.commercial):
            raise ValueError("订单或付款须归属已登记的试用团队。")
        return self


def annotate(row, feedback, actions, end):
    first_evidence = row.get("first_evidence_at")
    seconds = evidence_seconds(row["created"], first_evidence) if (first_evidence or 0) <= end else None
    baselines = sorted(item[2] for item in feedback if item[2] is not None) if seconds is not None else []
    original = median(baselines) if baselines else None
    verdict = row.get("recovery_status")
    if row.get("alert_episode_changed_at", end + 1) <= end and verification_outdated(row):
        verdict = "insufficient"
    helpful = set()
    for outcome, _, baseline, *_ in feedback:
        if outcome == "faster" and seconds is not None and (baseline is None or baseline > seconds):
            helpful.add(outcome)
        elif outcome == "narrower" and row.get("result_id"):
            helpful.add(outcome)
        elif outcome == "recovery" and row.get("verification_id") and verdict in {"recovered", "not_recovered"}:
            helpful.add(outcome)
    manual = [entry[3] for entry in feedback if len(entry) > 3 and entry[3] is not None]
    adoption = sorted({entry[4] for entry in feedback if len(entry) > 4 and entry[4] is not None})
    return {"event": row["id"], "created": row["created"], "provider": row["source"], "first_evidence_seconds": seconds,
            "operator_view_at": row.get("first_operator_view_at") if (row.get("first_operator_view_at") or 0) <= end else None,
            "original_process_seconds": original, "time_difference_seconds": None if original is None else round(original - seconds, 3),
            "operator_actions": sorted({name for name, _ in actions}),
            "first_operator_at": min((at for _, at in actions), default=None), "recovery": verdict, "helpful": sorted(helpful),
            "feedback_count": len(feedback), "manual_steps_reported": any(item[1] for item in feedback),
            "manual_checks_median": median(manual) if manual else None, "recommendation_use": adoption}


def collect_events(trial, base):
    path = base / trial.snapshot
    check = verify_snapshot(path, trial.snapshot_sha256)
    start, end = trial.start.timestamp(), trial.end.timestamp()
    with closing(read_only(path)) as db:
        tables = check["rows"]
        if not {"team_event", "team_event_audit"} <= tables.keys():
            raise ValueError("试用快照缺少事件或处置审计。")
        fields = {row[1] for row in db.execute("PRAGMA table_info(team_trial_feedback)")}
        extra = ", ".join(key if key in fields else "NULL" for key in ("manual_checks", "recommendation_use"))
        records = db.execute("SELECT id,data FROM team_event WHERE alert_key IS NOT NULL AND receiver IS NOT NULL "
                             "AND scope IN (SELECT value FROM json_each(?)) AND created>=? AND created<=? ORDER BY created,id",
                             (json.dumps(sorted(trial.scopes)), start, end))
        events = []
        for identifier, content in records:
            row = json.loads(content)
            if row.get("source") not in ALERTS:
                continue
            ops = [(action, at) for action, at in db.execute(
                "SELECT action,at FROM team_event_audit WHERE event=? AND at BETWEEN ? AND ?", (identifier, start, end))
                   if action in OPERATIONS]
            feedback = db.execute(
                f"SELECT outcome,manual_steps,baseline_seconds,{extra} FROM team_trial_feedback WHERE event=? AND updated_at<=? "
                "AND result_id IS ? AND verification_id IS ?",
                (identifier, end, row.get("result_id"), row.get("verification_id"))).fetchall() if "team_trial_feedback" in tables else []
            event = annotate(row, feedback, ops, end)
            event["reviewed"] = identifier in trial.reviewed_alerts
            events.append(event)
    if trial.reviewed_alerts - {event["event"] for event in events}:
        raise ValueError(f"{trial.team} 有经复核的告警不在指定服务、快照或试用时段内。")
    return events


def trial_result(trial, base):
    events = collect_events(trial, base)
    reviewed = {event["event"]: event for event in events if event["reviewed"] and event["operator_actions"]}
    followup = reviewed.get(trial.followup_unassisted)
    independently_followed = bool(followup and any(event["created"] < followup["created"] for event in reviewed.values()))
    first = reviewed.get(trial.onboarding_unassisted.event) if trial.onboarding_unassisted else None
    onboarding_seconds = None
    if first and first["first_evidence_seconds"] is not None:
        began = trial.onboarding_unassisted.started.timestamp()
        if trial.start.timestamp() <= began <= first["created"]:
            onboarding_seconds = round(first["created"] + first["first_evidence_seconds"] - began, 3)
    return {"team": trial.team, "environment": trial.environment, "snapshot_sha256": trial.snapshot_sha256,
            "start": trial.start.isoformat(), "end": trial.end.isoformat(), "scopes": len(trial.scopes),
            "elapsed_days": (trial.end.timestamp() - trial.start.timestamp()) / 86400,
            "onboarding_seconds": onboarding_seconds, "followup_unassisted": independently_followed,
            "events": events}


def eligible_events(result):
    return [event for event in result["events"] if event["reviewed"] and event["operator_actions"]]


def commercial_result(record, teams, base):
    qualifying = teams.get(record.team, [])
    received = record.recorded_at.timestamp()
    if received > time() or not any(event["first_operator_at"] <= received for event in qualifying):
        return {"team": record.team, "status": "requires_prior_live_usage"}
    with (base / record.evidence_file).open("rb") as evidence:
        checksum = file_digest(evidence, "sha256").hexdigest()
    if checksum != record.evidence_sha256:
        raise ValueError(f"{record.team} 的付费凭据校验值不匹配。")
    return {"team": record.team, "status": "document_available_for_review", "kind": record.kind,
            "amount": str(record.amount), "currency": record.currency, "quote_reference": record.quote_reference,
            "evidence_sha256": checksum}


def score(manifest, base):
    trials = [trial_result(trial, base) for trial in manifest.trials]
    external = [trial for trial in trials if trial["environment"] == "external_reviewed"]
    by_team = {trial["team"]: eligible_events(trial) for trial in external}
    observed = [event for events in by_team.values() for event in events]
    if len({event["event"] for event in observed}) != len(observed):
        raise ValueError("同一事件出现在多个外部团队的试用记录中，请核对快照来源。")
    active = [trial for trial in external if by_team[trial["team"]] and trial["elapsed_days"] >= TRIAL_DURATION_SECONDS / 86400]
    finished = [event for trial in active for event in by_team[trial["team"]]]
    commercial = [commercial_result(record, by_team, base) for record in manifest.commercial]
    checks = {"external_teams_two_weeks": len(active) >= 2,
              "monitoring_providers": len({event["provider"] for event in finished}) >= 2,
              "five_events": len(finished) >= 5,
              "three_helpful_events": sum(bool(event["helpful"]) for event in finished) >= 3,
              "independent_next_event": any(trial["followup_unassisted"] for trial in active),
              "onboarding_within_hour": any(trial["onboarding_seconds"] is not None and trial["onboarding_seconds"] <= 3600
                                            for trial in external),
              "paid_document_for_manual_review": any(item["status"] == "document_available_for_review" for item in commercial)}
    return {"status": "ready_for_manual_review" if all(checks.values()) else "awaiting_evidence", "checks": checks,
            "counts": {"external_teams_two_weeks": len(active), "monitored_incidents": len(finished),
                       "helpful_incidents": sum(bool(event["helpful"]) for event in finished)},
            "trials": trials, "commercial": commercial}


def main():
    parser = argparse.ArgumentParser(description="Summarize approved incident, adoption and commercial evidence.")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        path = args.manifest.resolve(strict=True)
        report = score(Manifest.model_validate_json(path.read_text(encoding="utf-8-sig")), path.parent)
        result = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            with stage_destination(args.out) as staged:
                staged.write_text(result + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(2, f"{error}\n")
    print(result)
    parser.exit(0 if report["status"] == "ready_for_manual_review" else 1)


if __name__ == "__main__":
    main()
