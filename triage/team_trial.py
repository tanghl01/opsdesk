"""Record a responder's assessment of a monitored incident."""

import json
from contextlib import closing
from itertools import groupby
from math import isfinite
from sqlite3 import Row
from statistics import median
from time import time
from typing import Literal

from pydantic import Field, StrictInt

from .desk_sources import ALERTS
from .pilot import Config
from .redaction import redact
from .team_onboarding import ONBOARDING_TARGET_SECONDS


class TrialFeedback(Config):
    outcome: Literal["faster", "narrower", "recovery", "no_help"]
    result_id: str | None = Field(max_length=100)
    verification_id: str | None = Field(max_length=100)
    manual_steps: str = Field(default="", max_length=500)
    baseline_seconds: int | None = Field(default=None, gt=0, le=86400)
    manual_checks: StrictInt | None = Field(default=None, ge=0, le=1_000)
    recommendation_use: Literal["used", "partly_used", "unused"] | None = None


def feedback_allowed(event):
    return (event.get("source") in ALERTS and bool(event.get("receiver"))
            and event.get("state") in {"complete", "closed", "failed", "human"})


def evidence_seconds(created, evidence_at):
    diff = evidence_at - created if isinstance(evidence_at, (int, float)) else None
    return round(diff, 3) if diff is not None and isfinite(diff) and diff >= 0 else None


def scoped_onboarding_activity(db, scopes, start, end):
    durations = []
    counts = dict(bound=0, restarted=0, waiting_for_data=0, waiting_for_alert=0, waiting_for_both=0)
    for began, covered, viewed, finished, restarted in db.execute(
        "SELECT started_at,coverage_at,viewed_at,finished_at,superseded_at FROM team_onboarding "
        "WHERE scope IN (SELECT value FROM json_each(?)) AND started_at BETWEEN ? AND ?",
        (scopes, start, end),
    ):
        counts["bound"] += 1
        if finished is not None and began <= finished <= end:
            durations.append(finished - began)
        elif restarted is not None and restarted <= end:
            counts["restarted"] += 1
        elif covered is None or covered > end:
            counts["waiting_for_both" if viewed is None or viewed > end else "waiting_for_data"] += 1
        else:
            counts["waiting_for_alert"] += 1
    return {**counts, "completed": len(durations), "within_target": sum(seconds <= ONBOARDING_TARGET_SECONDS for seconds in durations),
            "target_seconds": ONBOARDING_TARGET_SECONDS, "median_seconds": median(durations) if durations else None}


def scoped_trial_activity(store, scope_ids, days, *, include_records=False):
    end = time()
    start = end - days * 86400
    selected_scopes = sorted(scope_ids)
    scopes = json.dumps(selected_scopes)
    counts = {"events": 0, "closed": 0, "with_feedback": 0, "closed_without_feedback": 0,
              "adoption_reported": 0, "adopted": 0, "investigation_requested": 0, "without_first_evidence": 0}
    elapsed, manual, comparisons, awaiting_feedback, awaiting_evidence = [], [], [], [], []
    records = []
    with closing(store.connect()) as db:
        db.row_factory = Row
        db.execute("BEGIN")
        onboarding = scoped_onboarding_activity(db, scopes, start, end)
        rows = db.execute(
            "SELECT event.id,event.scope,event.state,event.created,json_extract(event.data,'$.title') AS title,"
            "json_extract(event.data,'$.first_evidence_at') AS evidence_at,"
            "json_extract(event.data,'$.evidence_requested_at') AS requested_at,"
            "json_extract(event.data,'$.source') AS provider,json_extract(event.data,'$.result_id') AS result_id,"
            "json_extract(event.data,'$.verification_id') AS verification_id,"
            "json_extract(event.data,'$.task_issue.reason') AS issue,feedback.outcome,feedback.baseline_seconds,"
            "feedback.manual_checks,feedback.recommendation_use "
            "FROM team_event AS event LEFT JOIN team_trial_feedback AS feedback ON feedback.event=event.id "
            "AND feedback.result_id IS json_extract(event.data,'$.result_id') "
            "AND feedback.verification_id IS json_extract(event.data,'$.verification_id') AND feedback.updated_at<=? "
            "WHERE event.scope IN (SELECT value FROM json_each(?)) AND event.created BETWEEN ? AND ? "
            "AND event.alert_key IS NOT NULL AND event.receiver IS NOT NULL "
            "AND json_extract(event.data,'$.source') IN (SELECT value FROM json_each(?)) "
            "ORDER BY event.created DESC,event.id DESC",
            (end, scopes, start, end, json.dumps(sorted(ALERTS))))
        for identifier, group in groupby(rows, key=lambda row: row["id"]):
            entries = list(group)
            event = entries[0]
            created, evidence_at = event["created"], event["evidence_at"]
            closed, rated = event["state"] == "closed", event["outcome"] is not None
            seconds = evidence_seconds(created, evidence_at) if isinstance(evidence_at, (int, float)) and evidence_at <= end else None
            counts["events"] += 1
            counts["closed"] += closed
            counts["with_feedback"] += rated
            event_ref = {"id": identifier, "scope": event["scope"], "created": created, "title": event["title"]}
            requested = event["requested_at"]
            investigation_requested = seconds is not None or (isinstance(requested, (int, float)) and created <= requested <= end)
            if investigation_requested:
                counts["investigation_requested"] += 1
                if seconds is None:
                    counts["without_first_evidence"] += 1
                    if len(awaiting_evidence) < 5:
                        awaiting_evidence.append({**event_ref, "state": event["state"], "issue": event["issue"]})
            if closed and not rated:
                counts["closed_without_feedback"] += 1
                if len(awaiting_feedback) < 5:
                    awaiting_feedback.append(event_ref)
            baselines = [entry["baseline_seconds"] for entry in entries if entry["baseline_seconds"] is not None]
            baseline = median(baselines) if baselines else None
            difference = baseline - seconds if baseline is not None and seconds is not None else None
            if seconds is not None:
                elapsed.append(seconds)
            if difference is not None:
                comparisons.append(difference)
            checks = [entry["manual_checks"] for entry in entries if entry["manual_checks"] is not None]
            checks_median = median(checks) if checks else None
            if checks_median is not None:
                manual.append(checks_median)
            usage = [entry["recommendation_use"] for entry in entries if entry["recommendation_use"] is not None]
            adopted = "used" in usage or "partly_used" in usage
            counts["adoption_reported"] += bool(usage)
            counts["adopted"] += adopted
            if include_records:
                records.append({
                    "event": identifier, "scope": event["scope"], "provider": event["provider"], "state": event["state"],
                    "created_at": created, "result_id": event["result_id"], "verification_id": event["verification_id"],
                    "investigation_requested": investigation_requested, "first_evidence_at": evidence_at if seconds is not None else None,
                    "first_evidence_seconds": seconds, "historical_seconds_median": baseline, "historical_sample_count": len(baselines),
                    "difference_seconds": round(difference, 3) if difference is not None else None,
                    "manual_checks_median": checks_median, "manual_checks_sample_count": len(checks),
                    "feedback_count": len(entries) if rated else 0, "recommendation_adopted": adopted if usage else None,
                    "recommendation_votes": {use: usage.count(use) for use in ("used", "partly_used", "unused")},
                })
    summary = {"start": start, "end": end, **counts, "onboarding": onboarding, "first_evidence_count": len(elapsed),
               "first_evidence_median_seconds": median(elapsed) if elapsed else None,
               "manual_checks_count": len(manual), "manual_checks_median": median(manual) if manual else None,
               "comparison_count": len(comparisons),
               "median_difference_seconds": round(median(comparisons), 3) if comparisons else None}
    if include_records:
        return {"format": 1, "scopes": selected_scopes, **summary, "records": records}
    return {**summary, "awaiting_feedback": awaiting_feedback, "awaiting_evidence": awaiting_evidence}


def current_feedback(db, event, actor):
    row = db.execute("SELECT outcome,manual_steps,baseline_seconds,updated_at,manual_checks,recommendation_use FROM team_trial_feedback "
                     "WHERE event=? AND actor=? AND result_id IS ? AND verification_id IS ?",
                     (event["id"], actor, event.get("result_id"), event.get("verification_id"))).fetchone()
    return dict(zip(("outcome", "manual_steps", "baseline_seconds", "updated_at", "manual_checks", "recommendation_use"),
                    row)) if row else None


def save_feedback(db, event, actor, payload):
    manual_steps = redact(payload.manual_steps).strip()
    prior = current_feedback(db, event, actor)
    details = payload.model_dump(include={"outcome", "manual_steps", "baseline_seconds", "manual_checks", "recommendation_use"})
    details["manual_steps"] = manual_steps
    if prior:
        for key in ("manual_checks", "recommendation_use"):
            if key not in payload.model_fields_set:
                details[key] = prior[key]
    if prior and all(prior[key] == value for key, value in details.items()):
        return prior, False
    db.execute("INSERT INTO team_trial_feedback(event,actor,outcome,manual_steps,baseline_seconds,updated_at,result_id,"
               "verification_id,manual_checks,recommendation_use) VALUES (?,?,?,?,?,?,?,?,?,?) "
               "ON CONFLICT(event,actor) DO UPDATE SET outcome=excluded.outcome, "
               "manual_steps=excluded.manual_steps,baseline_seconds=excluded.baseline_seconds,updated_at=excluded.updated_at,"
               "result_id=excluded.result_id,verification_id=excluded.verification_id,"
               "manual_checks=excluded.manual_checks,recommendation_use=excluded.recommendation_use",
               (event["id"], actor, payload.outcome, manual_steps, payload.baseline_seconds, time(),
                event.get("result_id"), event.get("verification_id"), details["manual_checks"], details["recommendation_use"]))
    return current_feedback(db, event, actor), True
