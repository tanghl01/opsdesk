"""Audit evidence from the first external OpsDesk team without running live queries."""

import argparse
import json
import math
import sqlite3
from contextlib import closing
from hashlib import file_digest, sha256
from pathlib import Path
from time import time
from typing import Literal
from zipfile import BadZipFile, ZipFile

from pydantic import AwareDatetime, Field, model_validator

from .maintenance import read_only, stage_destination, verify_snapshot
from .ops_workflow import measurements
from .pilot import Config, enrollment_rows, merge_enrollments, parse_base_catalog
from .pilot_preflight import fresh_timestamp
from .pilot_recovery import (check_historical_samples, check_metric_query, checked_contract, confirm_recovery,
                             historical_sample_fields, span_rows)
from .release_archive import MANIFEST, read_package
from .team_alerts import verification_outdated
from .team_onboarding import FIELDS as ONBOARDING_FIELDS, ONBOARDING_TARGET_SECONDS, intake_signature
from .trial_scorecard import Code, CommercialRecord, EventID, Hash, Trial, commercial_result, eligible_events, trial_result


REQUIRED_OPERATIONS = {"deployment", "upgrade_rollback", "backup_restore", "access_isolation", "action_audit"}
OBSERVATION_SECONDS = 7 * 86400
SYMPTOMS = {"http_502": {"http_502"}, "request_latency": {"http_p95", "ttft"},
            "instance_down": {"scrape", "probe_ok", "engine_ready", "deploy_gap"}}
STACKS = {"grafana_prometheus": ("grafana", "prometheus"),
          "alertmanager_prometheus": ("alertmanager", "prometheus"), "zabbix": ("zabbix", "zabbix")}


class Proof(Config):
    file: Path
    sha256: Hash

    def verified(self, base):
        path = (base / self.file).resolve(strict=True)
        with path.open("rb") as data:
            observed = file_digest(data, "sha256").hexdigest()
        if observed != self.sha256:
            raise ValueError("验收材料的 SHA-256 与清单不符。")
        return path

    def text(self, base):
        data = (base / self.file).read_bytes()
        if sha256(data).hexdigest() != self.sha256:
            raise ValueError("验收材料的 SHA-256 与清单不符。")
        return data.decode("utf-8-sig")


class OperationsReview(Config):
    reviewer: Code
    reviewed_at: AwareDatetime
    evidence: Proof
    checks: set[Literal["deployment", "upgrade_rollback", "backup_restore", "access_isolation", "action_audit"]]


class IncidentReview(Config):
    event: EventID
    verification: EventID
    symptom: Literal["http_502", "request_latency", "instance_down"]
    expected_recovery: Literal["recovered", "not_recovered", "insufficient"]
    reviewer: Code
    evidence: Proof


class PilotCommercial(CommercialRecord):
    kind: Literal["accepted_paid_pilot_quote", "signed_paid_order", "first_payment"]


class FirstTeamManifest(Config):
    release: Code | None = None
    release_package: Proof | None = None
    stack: Literal["grafana_prometheus", "alertmanager_prometheus", "zabbix"] | None = None
    trial: Trial | None = None
    catalog: Proof | None = None
    enrollment_snapshot: Proof | None = None
    onboarding_record: EventID | None = None
    preflight: Proof | None = None
    operations: OperationsReview | None = None
    incidents: list[IncidentReview] = Field(default_factory=list, max_length=2000)
    commercial: list[PilotCommercial] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_evidence(self):
        if len({row.event for row in self.incidents}) != len(self.incidents):
            raise ValueError("同一事件只保留一条本轮人工复核记录。")
        if self.commercial and (not self.trial or any(item.team != self.trial.team for item in self.commercial)):
            raise ValueError("报价或付款材料须归属本轮试用团队。")
        if self.incidents and (not self.trial or any(row.event not in self.trial.reviewed_alerts for row in self.incidents)):
            raise ValueError("故障复测记录须对应本轮已复核的正式告警。")
        return self


def scopes_from(manifest, base):
    if not manifest.catalog:
        return {}
    catalog = parse_base_catalog(manifest.catalog.text(base))
    if manifest.enrollment_snapshot:
        path = manifest.enrollment_snapshot.verified(base)
        verify_snapshot(path, manifest.enrollment_snapshot.sha256, kind="enrollments")
        with closing(read_only(path)) as db:
            catalog = merge_enrollments(catalog, enrollment_rows(db))
    return {scope.id: scope for scope in catalog.services}


def verified_release_package(manifest, base):
    if not manifest.release_package:
        return None
    path = manifest.release_package.verified(base)
    metadata = read_package(path)
    if metadata["version"] != manifest.release:
        raise ValueError("试用包的版本与验收清单中的 release 不一致。")
    with ZipFile(path) as archive:
        manifest_sha256 = sha256(archive.read(MANIFEST)).hexdigest()
    return {"version": metadata["version"], "sha256": manifest.release_package.sha256,
            "manifest_sha256": manifest_sha256}


def preflight_result(manifest, base, scopes, start, end, *, release_package=None):
    if not manifest.preflight or not manifest.release or not manifest.stack:
        return False
    report = json.loads(manifest.preflight.text(base))
    if (not isinstance(report, dict) or report.get("kind") != "live_intake_preflight" or report.get("status") != "ready"
            or report.get("live_alert_only") is not True or report.get("release") != manifest.release):
        return False
    if release_package and report.get("release_manifest_sha256") != release_package["manifest_sha256"]:
        return False
    provider, metrics = STACKS[manifest.stack]
    checks = {row["id"]: row for row in report["services"]}
    if len(checks) != len(report["services"]) or set(checks) != manifest.trial.scopes:
        return False
    for identifier, row in checks.items():
        if (identifier not in scopes or row.get("status") != "ready" or row.get("metric_provider") != metrics
                or row.get("scope_revision") != scopes[identifier].revision()
                or not fresh_timestamp(row.get("checked_at"), end, start)):
            return False
        rules = row["recovery_checks"]
        required = {rule.probe for rule in scopes[identifier].recovery}
        if (not required or len(rules) != len(required)
                or {item["probe"] for item in rules if item["state"] == "ready"} != required):
            return False
        current, baseline = row["windows"]["current"], row["windows"]["baseline"]
        if not (len(current) == len(baseline) == 2 and
                all(fresh_timestamp(point, row["checked_at"], None) for point in current + baseline) and
                baseline[0] < baseline[1] <= current[0] < current[1]):
            return False
        if not any(item["provider"] == provider and item["proof"] == "live" and item["usable"] is True
                   and fresh_timestamp(item["last_live_at"], row["checked_at"], start)
                   for item in row["alert_delivery"]["receivers"]):
            return False
    return True


def load_run(db, identifier):
    row = db.execute("SELECT result FROM runs WHERE id=?", (identifier,)).fetchone() if identifier else None
    return json.loads(row[0]) if row else None


def supports_symptom(rows, symptom, scope_id):
    for row in rows:
        key, value, before = row.get("probe"), row.get("current"), row.get("baseline")
        if (key not in SYMPTOMS[symptom] or row.get("source") != scope_id
                or type(value) not in (int, float) or not math.isfinite(value)):
            continue
        if symptom == "http_502" or key == "deploy_gap":
            if value > 0:
                return True
        elif symptom == "instance_down":
            if value < 100:
                return True
        elif type(before) in (int, float) and math.isfinite(before) and value > before:
            return True
    return False


def review_recovery(scope, prior, report, changed_at, expected, end):
    if not report or not report.get("evidence") or not fresh_timestamp(report.get("anchor"), end, None):
        return ["verification_evidence_missing"], []
    if (not scope or not prior or prior.get("pilot_scope") != scope.id or report.get("pilot_scope") != scope.id
            or prior.get("catalog_revision") != scope.revision() or report.get("catalog_revision") != scope.revision()
            or report.get("recovery_of") != prior.get("id") or report.get("metric_routes") != prior.get("metric_routes")):
        return ["verification_scope_or_policy_unverified"], []
    window = prior.get("window_seconds")
    anchor = report["anchor"]
    if (not window or changed_at is None or report.get("window_seconds") != window
            or anchor - window < max(changed_at, prior["anchor"])):
        return ["disposition_or_post_change_window_missing"], []
    try:
        contract = {rule["id"]: rule for rule in checked_contract(scope, prior)}
        rows = report["evidence"]
        if not contract or len(rows) != len(contract) or {row["id"] for row in rows} != contract.keys():
            raise ValueError("复测指标不完整")
        samples = {}
        targets, bindings = scope.resolved_metric_probes(), scope.metric_bindings()
        baseline = prior["anchor"] - prior["baseline_offset_seconds"]
        sample_history = historical_sample_fields(contract.values(), prior.get("evidence", ()))

        def check_row(row, key):
            if (row.get("source"), row.get("probe"), row.get("start"), row.get("end"),
                    row.get("baseline_start"), row.get("baseline_end")) != (
                        scope.id, key, anchor - window, anchor, baseline - window, baseline):
                raise ValueError("原始查询的指标、服务或时间不一致")
            if row["current"] is not None and (type(row["current"]) not in (int, float) or not math.isfinite(row["current"])):
                raise ValueError("复测读数无效")
            check_metric_query(row, scope.id, targets, bindings, window, require_target=bool(report.get("metric_routes")))

        for row in rows:
            rule = contract[row["id"]]
            check_historical_samples(row, sample_history[rule["id"]])
            check_row(row, rule["probe"])
            proof = row["sample_evidence"]
            check_row(proof, rule["sample_probe"])
            if proof["id"] != "V:" + rule["sample_probe"] or proof["current"] != row["samples"]:
                raise ValueError("复测样本量与原始查询不一致")
            previous = samples.setdefault(rule["sample_probe"], proof)
            if previous.get("current") != proof["current"]:
                raise ValueError("同一窗口的样本量不一致")
            samples[rule["probe"]] = row
        rebuilt = span_rows(list(contract.values()), list(samples.values()), measurements)
        states = [row["passed"] for row in rebuilt]
        observed = "not_recovered" if False in states else "insufficient" if None in states else "recovered"
        issues = []
        if report.get("recovery_status") != observed:
            issues.append("report_differs_from_recomputed_recovery")
        if report.get("recovery_status") != expected or observed != expected:
            issues.append("false_recovery_review" if report.get("recovery_status") == "recovered"
                          and expected != "recovered" else "recovery_review_disagrees")
    except (ValueError, KeyError, TypeError):
        return ["verification_readings_or_policy_unverified"], []
    return [], issues


def recovery_checks(db, event, scope, review, end):
    issues = set()
    gaps = []
    reviewed = False
    for attempt in (event, *event.get("history", ())):
        identifier = attempt.get("verification_id")
        closed_in_window = attempt is event and event["state"] == "closed" and (event.get("closed_at") or end) <= end
        claimed = attempt.get("recovery_status") == "recovered" or closed_in_window
        if not identifier and not claimed:
            continue
        report = load_run(db, identifier)
        anchor = (report or {}).get("anchor", attempt.get("verification_anchor"))
        if anchor is not None and anchor > end:
            continue
        prior = load_run(db, attempt.get("result_id"))
        verdict = (report or {}).get("recovery_status")
        if claimed or verdict == "recovered":
            try:
                if scope is None or (attempt is event and event.get("alert_episode_changed_at", end + 1) <= end
                                     and verification_outdated(event)):
                    raise ValueError("Current recovery scope or window no longer valid")
                confirm_recovery(scope, prior, report, attempt.get("changed_at"), measurements,
                                 saved_samples=event.get("verification_samples") if attempt is event else None)
            except (KeyError, ValueError, TypeError):
                issues.add("recovery_claim_could_not_be_revalidated")
        if attempt is event and review and review.verification == identifier:
            reviewed = True
            gaps, review_issues = review_recovery(scope, prior, report, attempt.get("changed_at"), review.expected_recovery, end)
            issues.update(review_issues)
            if verdict == "recovered" and review.expected_recovery != "recovered":
                issues.add("false_recovery_review")
            if not supports_symptom((prior or {}).get("evidence", ()), review.symptom, event["scope"]):
                gaps.append("fault_metric_missing")
    if review and not reviewed:
        gaps.append("reviewed_verification_missing_from_trial_window")
    return sorted(issues), gaps


def incident_results(manifest, base, scopes, trial, start, end):
    reviews = {review.event: review for review in manifest.incidents}
    coverage, disputed = [], []
    if not trial:
        return coverage, disputed
    eligible = {event["event"] for event in eligible_events(trial)} if trial["environment"] == "external_reviewed" else set()
    expected_provider = STACKS[manifest.stack][0] if manifest.stack else None
    with closing(read_only(base / manifest.trial.snapshot)) as db:
        rows = db.execute("SELECT data FROM team_event WHERE alert_key IS NOT NULL AND receiver IS NOT NULL "
                          "AND scope IN (SELECT value FROM json_each(?)) AND created BETWEEN ? AND ?",
                          (json.dumps(sorted(manifest.trial.scopes)), start, end))
        for raw, in rows:
            event = json.loads(raw)
            review = reviews.get(event["id"])
            issues, missing = recovery_checks(db, event, scopes.get(event["scope"]), review, end)
            if issues:
                disputed.append({"event": event["id"], "issues": issues})
            if review:
                review.evidence.verified(base)
                if event["id"] not in eligible:
                    missing.append("no_reviewed_operator_action")
                if event["source"] != expected_provider:
                    missing.append("alert_provider_does_not_match_trial")
                coverage.append({"event": event["id"], "symptom": review.symptom,
                                 "verification": review.verification, "evidence_sha256": review.evidence.sha256,
                                 "status": "verified" if not issues and not missing else "needs_review",
                                 "issues": sorted(set(issues + missing))})
    return coverage, disputed


def score(manifest, base):
    release_package = verified_release_package(manifest, base)
    if not manifest.trial:
        return {"status": "awaiting_evidence", "checks": {"one_external_team": False},
                "remaining": ["填写首个试用团队、试用窗口和事件快照。"], "release_package": release_package}
    trial = trial_result(manifest.trial, base)
    start, end = manifest.trial.start.timestamp(), manifest.trial.end.timestamp()
    scopes = scopes_from(manifest, base)
    cases, issues = incident_results(manifest, base, scopes, trial, start, end)
    live = trial["environment"] == "external_reviewed"
    reviewed = eligible_events(trial) if live else []
    onboard = manifest.trial.onboarding_unassisted
    event = next((item for item in trial["events"] if onboard and item["reviewed"] and item["event"] == onboard.event), None)
    opened = event["operator_view_at"] if event else None
    began = onboard.started.timestamp() if onboard else None
    seconds = (opened - began if opened and began and start <= began <= event["created"] <= opened <= end else None)
    onboarding_source = "reviewer_timestamps" if seconds is not None else None
    view_seconds = seconds
    if manifest.onboarding_record:
        measurement = recorded_onboarding(manifest, base, trial, scopes, start, end)
        seconds, view_seconds = measurement if measurement else (None, None)
        onboarding_source = "workbench" if seconds is not None else None
    operations = manifest.operations
    if operations:
        operations.evidence.verified(base)
    commercial = [commercial_result(item, {trial["team"]: reviewed}, base) for item in manifest.commercial]
    ready = {case["symptom"] for case in cases if case["status"] == "verified"}
    checks = {"one_external_team": live,
              "two_or_three_services": 2 <= trial["scopes"] <= 3 and manifest.trial.scopes <= scopes.keys(),
              "live_monitoring_preflight": preflight_result(manifest, base, scopes, start, end, release_package=release_package),
              "independent_onboarding_within_15_minutes": seconds is not None and seconds <= ONBOARDING_TARGET_SECONDS,
              "at_least_one_week": end - start >= OBSERVATION_SECONDS,
              "independent_followup": trial["followup_unassisted"],
              "three_faults_reviewed": ready == SYMPTOMS.keys() and all(case["status"] == "verified" for case in cases),
              "no_unverified_recovery_claims": bool(cases) and not issues,
              "operations_document_for_review": bool(operations and start <= operations.reviewed_at.timestamp() <= time()
                                                      and operations.checks == REQUIRED_OPERATIONS),
              "commercial_document_for_review": any(item["status"] == "document_available_for_review" for item in commercial)}
    return {"status": "ready_for_manual_review" if all(checks.values()) else "awaiting_evidence", "checks": checks,
            "remaining": [key for key, passed in checks.items() if not passed],
            "trial": trial, "release": manifest.release, "release_package": release_package, "stack": manifest.stack,
            "onboarding_to_operator_view_seconds": round(view_seconds, 3) if view_seconds is not None else None,
            "onboarding_elapsed_seconds": round(seconds, 3) if seconds is not None else None,
            "onboarding_evidence_source": onboarding_source,
            "incidents": cases, "recovery_issues": issues, "commercial": commercial,
            "operations_evidence_sha256": operations.evidence.sha256 if operations else None}


def recorded_onboarding(manifest, base, trial, scopes, start, end):
    provider = STACKS[manifest.stack][0] if manifest.stack else None
    snapshot = base / manifest.trial.snapshot
    if not provider or "team_onboarding" not in verify_snapshot(snapshot, manifest.trial.snapshot_sha256)["rows"]:
        return None
    with closing(read_only(snapshot)) as db:
        row = db.execute(f"SELECT {','.join(ONBOARDING_FIELDS)},operator FROM team_onboarding WHERE id=? "
                         "AND superseded_at IS NULL", (manifest.onboarding_record,)).fetchone()
        if not row:
            return None
        evidence = dict(zip(ONBOARDING_FIELDS, row))
        scope = scopes.get(evidence["scope"])
        event = next((item for item in trial["events"] if item["event"] == evidence["event"] and item["reviewed"]), None)
        if not scope or not event or event["provider"] != provider or evidence["signature"] != intake_signature(scope):
            return None
        created, began, viewed, coverage, finished = (event["created"], evidence["started_at"], evidence["viewed_at"],
                                                      evidence["coverage_at"], evidence["finished_at"])
        if (not all(type(value) in (int, float) and math.isfinite(value) for value in (created, began, viewed, coverage, finished))
                or not (start <= began <= created <= viewed <= end and began <= coverage <= end
                        and finished == max(coverage, viewed))):
            return None
        if not recorded_coverage_matches(db, manifest.onboarding_record, began, coverage, len(scope.recovery)):
            return None
        persisted = db.execute("SELECT scope,receiver,json_extract(data,'$.alert_intake_revision') FROM team_event WHERE id=?",
                               (event["event"],)).fetchone()
        if persisted != (scope.id, evidence["receiver"], evidence["revision"]):
            return None
        audit = db.execute("SELECT 1 FROM team_event_audit WHERE event=? AND actor=? AND action=? AND at>=? AND at<=? LIMIT 1",
                           (event["event"], row[-1], "onboarding_view:" + manifest.onboarding_record, viewed, end)).fetchone()
    return (finished - began, viewed - began) if audit else None


def recorded_coverage_matches(db, record_id, began, coverage, expected_total):
    columns = {row[1] for row in db.execute("PRAGMA table_info(team_onboarding)")}
    required = {"bound_at", "coverage_check"}
    if not required & columns:
        return True
    if not required <= columns:
        return False
    bound, raw = db.execute("SELECT bound_at,coverage_check FROM team_onboarding WHERE id=?", (record_id,)).fetchone()
    if bound is None and raw is None:
        return True
    try:
        check = json.loads(raw)
        first_read, checked_at, ready, total = (check[key] for key in ("checked_from_at", "checked_at", "ready", "total"))
    except (TypeError, ValueError, KeyError):
        return False
    bound = began if bound is None else bound
    return (all(type(value) in (int, float) and math.isfinite(value) for value in (bound, first_read, checked_at))
            and began <= bound <= first_read <= checked_at == coverage
            and type(ready) is int and type(total) is int and ready == total == expected_total and total > 0)


def main():
    parser = argparse.ArgumentParser(description="Audit the first team's monitored incident and trial evidence.")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        path = args.manifest.resolve(strict=True)
        manifest = FirstTeamManifest.model_validate_json(path.read_text(encoding="utf-8-sig"))
        report = score(manifest, path.parent)
        result = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            with stage_destination(args.out) as staged:
                staged.write_text(result + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, BadZipFile) as error:
        parser.exit(2, f"{error}\n")
    print(result)
    parser.exit(0 if report["status"] == "ready_for_manual_review" else 1)


if __name__ == "__main__":
    main()
