"""Summarize a candidate's pilot evidence without mixing trial windows or lab results."""

import argparse
import json
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from zipfile import BadZipFile

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError, model_validator

from .pilot import Config
from .release import digest, read_package

SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
REPORTS = ("preflight", "routing", "knowledge", "replay", "latency", "rollback")
REVIEWS = {
    "alert_delivery": "原生投递鉴权、同一告警重试十次去重、恢复通知和待归属处理",
    "permissions": "公司单点登录、权限矩阵、只读数据源、审计与模型输入脱敏",
    "operator_controls": "暂停、接管、重试、恢复进度及关闭前必验项校验",
    "model_failures": "模型超时、限流、格式错误、用量记录及继续只读取证",
    "durability": "十起并发事件无入库丢失、备份恢复后抽查事件和证据",
}


class FileProof(Config):
    path: Path
    sha256: SHA256


class Review(Config):
    by: Text
    outcome: Literal["passed", "failed"]
    evidence: FileProof


class Pilot(Config):
    name: Text
    environment: Literal["company", "lab"]
    start: AwareDatetime
    end: AwareDatetime
    services: dict[Text, Text] = Field(min_length=1)
    model: Text | None = None
    prometheus_job: Text
    prometheus_instances: set[Text] = Field(min_length=1)
    candidate: FileProof
    # The submitter associates artifacts without intrinsic trial identifiers with this window.
    submitted_by: Text
    reports: dict[Literal["preflight", "routing", "knowledge", "replay", "latency", "rollback"], FileProof] = Field(
        default_factory=dict
    )
    reviews: dict[Literal["alert_delivery", "permissions", "operator_controls", "model_failures", "durability"], Review] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def chronological_window(self):
        if self.end <= self.start:
            raise ValueError("试点结束时间必须晚于开始时间。")
        return self


def object_report(directory, proof):
    raw = (directory / proof.path).read_bytes()
    if sha256(raw).hexdigest() != proof.sha256:
        raise ValueError("文件的 SHA-256 与清单不一致。")
    report = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(report, dict):
        raise ValueError("报告必须为 JSON 对象。")
    return report


def verify_candidate(directory, proof):
    path = directory / proof.path
    if digest(path) != proof.sha256:
        raise ValueError("候选包的 SHA-256 与清单不一致。")
    return read_package(path)["version"]


def approved_preflight(report, pilot, release):
    services = report["services"]
    checked = datetime.fromtimestamp(report["started_at"], tz=pilot.start.tzinfo)
    providers_by_service = [
        {receiver["provider"] for receiver in service["alert_delivery"]["receivers"]
         if receiver["usable"] is True and receiver["proof"] == "live"
         and pilot.start.timestamp() <= receiver["last_live_at"] <= checked.timestamp()}
        for service in services
    ]
    return (
        report["kind"] == "live_intake_preflight"
        and report["release"] == release
        and report["live_alert_only"] is True
        and pilot.start <= checked <= pilot.end
        and len(services) == len(pilot.services)
        and {service["id"]: service["scope_revision"] for service in services} == pilot.services
        and {"grafana", "alertmanager"} <= set().union(*providers_by_service)
        and all(providers_by_service)
        and all(service["status"] == "ready" for service in services)
    )


def meets(value, minimum):
    return type(value) in (int, float) and minimum <= value < float("inf")


def meets_rate(value, minimum):
    return meets(value, minimum) and value <= 1


def latency_scope_matches(report, pilot):
    window = report["window"]
    return (datetime.fromisoformat(window["start"]) == pilot.start
            and datetime.fromisoformat(window["end"]) == pilot.end
            and report["job"] == pilot.prometheus_job
            and set(report["instances"]) == pilot.prometheus_instances)


def approved_latency(report):
    if report["collection_issues"]:
        return False
    for key, limit in (("alert_ack", 2), ("first_evidence", 30), ("ui_evidence_display", 3)):
        entry = report["latency"][key]
        if (entry["status"] != "passed" or entry["p95_limit_seconds"] != limit
                or not meets(entry["observations"], 20) or not meets_rate(entry["within_limit_fraction"], 0.95)):
            return False
    for key, limit, unit in (("first_evidence_coverage", 30, "investigations"),
                             ("ui_evidence_coverage", 3, "evidence_items")):
        entry = report[key]
        if (entry["status"] != "passed" or entry["deadline_seconds"] != limit
                or not meets(entry["mature_" + unit], 20) or not meets_rate(entry["within_limit_fraction"], 0.95)):
            return False
    first = report["first_evidence_coverage"]["backup_sha256"]
    return bool(first) and first == report["ui_evidence_coverage"]["backup_sha256"]


REPLAY_MINIMUMS = {
    "recorded_incidents": (60, None),
    "recorded_layer_labels": (60, None),
    "recorded_layer_accuracy": (1, 0.85),
    "counterevidence": (1, 0.90),
    "evidence_and_expected_recovery": (1, 1),
    "fixture_layer_regressions": (0, None),
    "insufficient_evidence_abstention": (0, None),
    "false_recoveries": (30, None),
    "actionable_reports": (30, 0.80),
    "first_evidence_speedup": (60, 0.30),
    "repeat_query_reduction": (60, 0.30),
    "approved_model_exercised": (1, None),
    "recorded_model_supported_accuracy": (1, 0.85),
    "recorded_model_counterevidence": (1, 0.90),
}


def approved_replay(report, pilot):
    if (not pilot.model or report["mode"] != "approved_model" or report["model_name"] != pilot.model
            or report["false_recoveries"] or report["invalid_replays"] or report["unsupported_layers"]):
        return False
    gates = report["gates"]
    return all(
        gates[name]["status"] == "passed"
        and meets(gates[name]["samples"], samples)
        and (rate is None or meets_rate(gates[name]["value"], rate))
        for name, (samples, rate) in REPLAY_MINIMUMS.items()
    )


def report_matches(name, report, pilot, release):
    if name == "preflight":
        return approved_preflight(report, pilot, release)
    if name == "latency":
        return approved_latency(report)
    if name == "replay":
        return approved_replay(report, pilot)
    if name == "routing":
        return (meets(report["recorded_cases"], 100) and meets(report["recorded_positive_cases"], 1)
                and meets_rate(report["recorded_correct_match_rate"], 0.98)
                and report["misroutes"] == report["cross_environment_misroutes"] == []
                and all(case["expected_scope"] is None or case["expected_scope"] in pilot.services
                        for case in report["cases"] if case["origin"] == "recorded"))
    if name == "knowledge":
        recorded = [case for case in report["cases"] if case["origin"] == "recorded"]
        return (meets(report["recorded_positive_cases"], 60) and meets_rate(report["recorded_hit_at_5"], 0.90)
                and report["isolation_passed"] is True
                and all(case["scope"] in pilot.services and not case["isolation_violations"] for case in recorded))
    previous, candidate, rolled_back = report["versions"]
    return (
        candidate == release and previous == rolled_back and previous != candidate
        and report["package_sha256"] == pilot.candidate.sha256
        and report["rollback_kept_candidate_event"] is True
    )


def reported_outcomes(name, report):
    if name == "replay":
        return {key: gate["status"] for key, gate in report.get("gates", {}).items()}
    if name == "latency":
        entries = {**report.get("latency", {})}
        for key in ("first_evidence_coverage", "ui_evidence_coverage"):
            if key in report:
                entries[key] = report[key]
        return {key: entry["status"] for key, entry in entries.items()}
    if name == "preflight":
        return {service["id"]: service["status"] for service in report.get("services", ())}
    return {}


def check_report(name, directory, proof, pilot, release):
    if proof is None:
        return {"status": "missing"}
    result = {"path": str(proof.path), "sha256": proof.sha256}
    try:
        report = object_report(directory, proof)
        # The native integration runner emits the preflight as part of its report.
        if name == "preflight" and "preflight" in report:
            if report["package_sha256"] != pilot.candidate.sha256:
                return {**result, "status": "unverified", "reason": "candidate_hash_mismatch"}
            report = report["preflight"]
        source = report["status"]
        result.update(reported_status=source, subchecks=reported_outcomes(name, report))
        if ((name == "latency" and not latency_scope_matches(report, pilot))
                or (name == "preflight" and report["release"] != release)):
            return {**result, "status": "unverified", "reason": "report_scope_or_version_mismatch"}
        if source in ("failed", "not_ready"):
            return {**result, "status": "failed"}
        if source in ("insufficient_samples", "insufficient_data"):
            return {**result, "status": "insufficient"}
        expected = "ready" if name == "preflight" else "passed"
        if source == expected and report_matches(name, report, pilot, release):
            return {**result, "status": "passed"}
        return {**result, "status": "unverified", "reason": "report_scope_or_criteria_mismatch"}
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return {**result, "status": "unverified", "reason": "unreadable_or_invalid_report"}


def check_review(directory, review, criteria):
    if review is None:
        return {"status": "missing", "criteria": criteria}
    proof = review.evidence
    result = {"criteria": criteria, "reviewed_by": review.by, "path": str(proof.path), "sha256": proof.sha256}
    try:
        matches = digest(directory / proof.path) == proof.sha256
    except OSError:
        matches = False
    if not matches:
        return {**result, "status": "unverified", "reason": "unreadable_or_changed_evidence"}
    return {**result, "status": "reviewed" if review.outcome == "passed" else "failed"}


def evaluate(pilot, directory, *, now):
    release = verify_candidate(directory, pilot.candidate)
    window = pilot.end - pilot.start
    checks = {
        "company_environment": "declared" if pilot.environment == "company" else "lab",
        "pilot_service_count": "passed" if 3 <= len(pilot.services) <= 5 else "insufficient",
        "pilot_duration": "passed" if window >= timedelta(days=14) else "insufficient",
        "pilot_ended": "passed" if pilot.end <= now else "pending",
    }
    reports = {name: check_report(name, directory, pilot.reports.get(name), pilot, release) for name in REPORTS}
    reviews = {name: check_review(directory, pilot.reviews.get(name), criteria) for name, criteria in REVIEWS.items()}
    ready = (all(value in ("passed", "declared") for value in checks.values())
             and all(row["status"] == "passed" for row in reports.values())
             and all(row["status"] == "reviewed" for row in reviews.values()))
    return {
        "kind": "pilot_readiness", "status": "ready_for_signoff" if ready else "not_ready",
        "pilot": pilot.name, "environment": pilot.environment, "submitted_by": pilot.submitted_by,
        "window": {"start": pilot.start.isoformat(), "end": pilot.end.isoformat()},
        "services": pilot.services, "release": release, "package_sha256": pilot.candidate.sha256,
        "checks": checks, "reports": reports, "reviews": reviews,
    }


def main():
    parser = argparse.ArgumentParser(description="Summarize OpsDesk pilot evidence for production sign-off.")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        manifest = args.manifest.resolve()
        pilot = Pilot.model_validate_json(manifest.read_text(encoding="utf-8-sig"))
        report = evaluate(pilot, manifest.parent, now=datetime.now().astimezone())
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as stream:
                stream.write(output)
        else:
            print(output, end="")
    except ValidationError as error:
        parser.error("、".join(".".join(map(str, item["loc"])) + " " + item["msg"]
                              for item in error.errors(include_input=False)))
    except (OSError, ValueError, BadZipFile) as error:
        parser.error(str(error))
    return 0 if report["status"] == "ready_for_signoff" else 1


if __name__ == "__main__":
    raise SystemExit(main())
