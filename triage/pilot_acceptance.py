"""Apply the OpsDesk pilot gates to a batch of labeled, frozen incidents."""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import Field, ValidationError

from .agent import configured_model
from .ops_hypotheses import DIRECT
from .pilot import Config
from .pilot_replay import load_replay, replay_case
from .session import requested_time

MIN_INCIDENTS = 60
MIN_REVIEWS = 30
MIN_ADVERSE = 30
LAYER_TARGET = 0.85
COUNTEREVIDENCE_TARGET = 0.90
CAUSES = set(DIRECT) - {"http", "first_token"}


class Counterexample(Config):
    layer: str
    probe: str


class PairedMeasurement(Config):
    measurement_ref: str = Field(min_length=1, max_length=160)
    manual_first_evidence_seconds: float = Field(gt=0)
    opsdesk_first_evidence_seconds: float = Field(gt=0)
    manual_repeat_queries: int = Field(ge=0)
    opsdesk_repeat_queries: int = Field(ge=0)


class Review(Config):
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reviewer: str = Field(min_length=1, max_length=120)
    actionable: bool
    paired: PairedMeasurement | None = None


class PilotCase(Config):
    id: str = Field(min_length=1, max_length=160)
    incident_id: str = Field(min_length=1, max_length=160)
    origin: Literal["recorded", "public_experiment", "fixture"]
    replay: str = Field(min_length=1, max_length=400)
    expected_layers: list[str] | None = None
    counterexample: Counterexample | None = None
    review: Review | None = None


class Dataset(Config):
    cases: list[PilotCase] = Field(min_length=1)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def load_dataset(path):
    if not path.is_dir():
        return Dataset.model_validate_json(path.read_text(encoding="utf-8-sig")), path.parent
    manifests = sorted(path.glob("*-manifest.json"))
    if not manifests:
        raise ValueError("目录中没有从 OpsDesk 下载的 *-manifest.json 样本清单。")
    cases = [case for manifest in manifests
             for case in Dataset.model_validate_json(manifest.read_text(encoding="utf-8-sig")).cases]
    return Dataset(cases=cases), path


def load_cases(dataset, directory):
    used_ids, recorded_incidents, snapshots, measurements = set(), set(), set(), set()
    directory = directory.resolve()
    prepared = []
    for item in dataset.cases:
        path = (directory / item.replay).resolve()
        if Path(item.replay).is_absolute() or not path.is_relative_to(directory):
            raise ValueError(f"样本 {item.id} 须引用清单目录内的回放文件。")
        case = load_replay(path)
        snapshot = digest([case.scope.id, case.window_seconds, requested_time(case.baseline_end),
                           requested_time(case.incident_end), requested_time(case.recovery_end),
                           case.observations, case.instances_502, case.instance_samples_502,
                           case.scrape_instances.model_dump(mode="json") if case.scrape_instances else None])
        if item.id in used_ids or snapshot in snapshots:
            raise ValueError(f"样本 {item.id} 的编号或观测窗口重复。")
        if item.origin == "recorded":
            if item.incident_id in recorded_incidents:
                raise ValueError(f"真实事故 {item.incident_id} 只计一次。")
            if case.source.startswith("fixture:"):
                raise ValueError(f"样本 {item.id} 的合成来源不能计作真实事故。")
            if case.source not in (f"recorded:{item.incident_id}", f"team-capture:{item.incident_id}"):
                raise ValueError(f"样本 {item.id} 缺少与事故编号一致的真实来源标识。")
            recorded_incidents.add(item.incident_id)
        if item.expected_layers is not None and set(item.expected_layers) - CAUSES:
            raise ValueError(f"样本 {item.id} 的预期故障层无效。")
        if item.counterexample and (item.counterexample.layer not in CAUSES or
                                    item.counterexample.probe not in DIRECT[item.counterexample.layer]):
            raise ValueError(f"样本 {item.id} 的反证指标不属于标注的故障层。")
        if item.review and item.review.paired:
            reference = item.review.paired.measurement_ref
            if reference in measurements:
                raise ValueError(f"样本 {item.id} 重复使用同一份人工对照测量。")
            measurements.add(reference)
        used_ids.add(item.id)
        snapshots.add(snapshot)
        prepared.append((item, case))
    return prepared


def model_queries(report):
    scheduled = {(event["round"], key) for event in report["trace"]
                 if event["operation"] == "select_ops_probes" and event.get("selected_by") == "model"
                 for key in event.get("model_query_ids", event["query_ids"])}
    stored = {row["id"] for row in report["evidence"]}
    executed = {(event.get("round"), row["id"]) for event in report["trace"] if event["operation"] == "read_ops_signal"
                for row in event["records"] if row["id"] in stored}
    return scheduled, scheduled & executed


def counterexample_result(report, annotation, model_reads):
    by_id = {row["id"]: row for row in report["evidence"]}
    rounds = [(event["round"], event["assessment"]) for event in report["trace"]
              if event["operation"] == "update_ops_hypothesis" and event["assessment"]["domain"] == annotation.layer]
    initial = next((number for number, assessed in rounds if assessed["status"] == "supported"), None)
    update = next(((number, key) for number, assessed in rounds if initial is not None and number > initial
                   and assessed["status"] in ("mixed", "narrowed") for key in assessed["counter"]
                   if key in by_id and by_id[key]["probe"] == annotation.probe), None)
    return {"passed": update is not None, "initial_round": initial, "counter_round": update[0] if update else None,
            "model_selected_counterexample": update in model_reads,
            "layer": annotation.layer, "probe": annotation.probe}


def score_case(item, case, model):
    replay = replay_case(case, model)
    investigation, verification = replay["investigation"], replay["verification"]
    observed_layer = investigation["priority_layer"]
    expected_layers = item.expected_layers
    correct = (None if expected_layers is None else observed_layer in expected_layers if expected_layers
               else observed_layer is None)
    planned, taken = model_queries(investigation)
    primary = (investigation.get("operator_plan") or {}).get("primary") or {}
    basis = set(primary.get("evidence", ())) if observed_layer and primary.get("mode") == "supported" else set()
    adverse = [{"scenario": "original", "observed": verification["recovery_status"]}] if case.expected != "recovered" else []
    missing = replay["missing_verification"]
    if missing and case.expected_when_missing != "recovered":
        adverse.append({"scenario": "missing", "observed": missing["recovery_status"]})

    # Stable across equivalent runs. The reviewer is tied to the evidence and recommendations they assessed.
    stable_report = {key: investigation[key] for key in ("priority_layer", "hypotheses", "evidence", "recommendations", "citations")}
    if "operator_plan" in investigation:
        stable_report["operator_plan"] = investigation["operator_plan"]
    stable_report["verification"] = {key: verification[key] for key in ("evidence", "recovery_status")}
    report_hash = digest(stable_report)
    review = item.review if item.review and item.review.report_sha256 == report_hash and item.origin == "recorded" else None
    outcomes = {}
    for call in replay["model_calls"]:
        outcomes.setdefault(call["phase"], Counter())[call["outcome"]] += 1
    return {"id": item.id, "incident_id": item.incident_id, "origin": item.origin, "source": case.source,
            "model": replay["model"], "model_calls": len(replay["model_calls"]),
            "model_call_outcomes": outcomes,
            "model_query_calls_ok": sum(call["phase"] == "query_selection" and call["outcome"] == "ok"
                                        for call in replay["model_calls"]),
            "model_query_ids": sorted(key for _, key in planned),
            "model_executed_query_ids": sorted(key for _, key in taken),
            "model_selected_support_ids": sorted(basis & {key for _, key in taken}),
            "layer": observed_layer, "expected_layers": expected_layers, "correct_layer": correct,
            "counterexample": counterexample_result(investigation, item.counterexample, taken) if item.counterexample else None,
            "checks": replay["checks"], "recovery": verification["recovery_status"], "adverse": adverse,
            "report_sha256": report_hash, "review_status": "matched" if review else "unmatched" if item.review else "missing",
            "review": review.model_dump() if review else None, "report": stable_report,
            "timeline": investigation["trace"]}


def gate(samples, minimum, rate=None, threshold=None, *, failed=False):
    status = ("failed" if failed else "insufficient_samples" if samples < minimum or threshold is not None and rate is None
              else "failed" if threshold is not None and rate < threshold else "passed")
    return {"status": status, "samples": samples, "minimum_samples": minimum, "value": rate, "threshold": threshold}


def fraction(results):
    return sum(results) / len(results) if results else None


def evaluate(dataset, directory, model=None):
    rows = []
    for item, case in load_cases(dataset, directory):
        row = score_case(item, case, model)
        if model is not None:
            reference = score_case(item, case, None)
            row["rules_baseline"] = {key: reference[key] for key in ("layer", "correct_layer", "counterexample", "recovery")}
        rows.append(row)
    report = summarize(rows, model_enabled=model is not None)
    return {**report, "model_name": getattr(model, "model_name", None)}


def summarize(rows, *, model_enabled):
    recorded = [row for row in rows if row["origin"] == "recorded"]
    labeled = [row for row in recorded if row["expected_layers"]]
    modeled = [row for row in labeled if row["model_query_calls_ok"] > 0]
    attributed = [row for row in modeled if row.get("model_selected_support_ids")]
    attributed_correct = sum(row["correct_layer"] is True for row in attributed)
    counter = [row["counterexample"]["passed"] for row in rows if row["counterexample"] is not None]
    recorded_counter = [row["counterexample"] for row in recorded if row["counterexample"] is not None]
    rules_comparison = [row for row in labeled if row.get("rules_baseline") is not None]
    recorded_adverse = sum(any(case["scenario"] == "original" for case in row["adverse"]) for row in recorded)
    other_adverse = sum(row["origin"] != "recorded" and any(case["scenario"] == "original" for case in row["adverse"])
                        for row in rows)
    missing_variants = sum(case["scenario"] == "missing" for row in rows for case in row["adverse"])
    false_recovered = [row["id"] + "/" + case["scenario"] for row in rows for case in row["adverse"]
                       if case["observed"] == "recovered"]
    reviews = [row["review"] for row in recorded if row["review"]]
    paired = [review["paired"] for review in reviews if review["paired"]]
    speed = repeated = None
    if paired:
        human = median(row["manual_first_evidence_seconds"] for row in paired)
        speed = 1 - median(row["opsdesk_first_evidence_seconds"] for row in paired) / human
        previous = sum(row["manual_repeat_queries"] for row in paired)
        if previous:
            repeated = 1 - sum(row["opsdesk_repeat_queries"] for row in paired) / previous
    integrity_failures = [row["id"] for row in rows if not all(row["checks"].values())]
    fixture_failures = [row["id"] for row in rows if row["origin"] != "recorded" and row["correct_layer"] is False]
    unsupported_layers = [row["id"] for row in rows if row["expected_layers"] == [] and row["layer"] is not None]
    gates = {
        "recorded_incidents": gate(len(recorded), MIN_INCIDENTS),
        "recorded_layer_labels": gate(sum(row["expected_layers"] is not None for row in recorded), MIN_INCIDENTS),
        "recorded_layer_accuracy": gate(len(labeled), 1, fraction([row["correct_layer"] for row in labeled]), LAYER_TARGET),
        "counterevidence": gate(len(counter), 1, fraction(counter), COUNTEREVIDENCE_TARGET),
        "evidence_and_expected_recovery": gate(len(rows), 1, fraction([row["id"] not in integrity_failures for row in rows]),
                                              1, failed=bool(integrity_failures)),
        "fixture_layer_regressions": gate(sum(row["origin"] != "recorded" for row in rows), 0, failed=bool(fixture_failures)),
        "insufficient_evidence_abstention": gate(sum(row["expected_layers"] == [] for row in rows), 0,
                                                failed=bool(unsupported_layers)),
        "false_recoveries": gate(recorded_adverse, MIN_ADVERSE, failed=bool(false_recovered)),
        "actionable_reports": gate(len(reviews), MIN_REVIEWS, fraction([review["actionable"] for review in reviews]), 0.80),
        "first_evidence_speedup": gate(len(paired), MIN_INCIDENTS, speed, 0.30),
        "repeat_query_reduction": gate(len(paired), MIN_INCIDENTS, repeated, 0.30),
        "approved_model_exercised": gate(len(modeled) if model_enabled else 0, 1),
    }
    attributed_accuracy = attributed_correct / len(labeled) if model_enabled and labeled else None
    model_counter_rate = fraction([item.get("model_selected_counterexample", False) for item in recorded_counter]) if model_enabled else None
    gates["recorded_model_supported_accuracy"] = gate(len(labeled) if model_enabled else 0, 1, attributed_accuracy, LAYER_TARGET)
    gates["recorded_model_counterevidence"] = gate(len(recorded_counter) if model_enabled else 0, 1,
                                                   model_counter_rate, COUNTEREVIDENCE_TARGET)
    statuses = {entry["status"] for entry in gates.values()}
    status = "failed" if "failed" in statuses else "insufficient_samples" if "insufficient_samples" in statuses else "passed"
    return {"status": status, "mode": "approved_model" if model_enabled else "rules", "gates": gates,
            "false_recoveries": false_recovered, "invalid_replays": integrity_failures, "fixture_regressions": fixture_failures,
            "unsupported_layers": unsupported_layers,
            "recovery_sample_counts": {"recorded_original_adverse": recorded_adverse,
                                       "other_original_adverse": other_adverse, "synthetic_missing_variants": missing_variants},
            "recorded_model_coverage": {"diagnosable": len(labeled), "successful_model_selection": len(modeled),
                                        "fallback": sum(row["model"] == "local_fallback" for row in labeled),
                                        "no_successful_model_selection": len(labeled) - len(modeled),
                                        "accuracy_after_successful_model_selection": fraction([row["correct_layer"] for row in modeled]),
                                        "with_model_selected_support": len(attributed),
                                        "correct_with_model_selected_support": attributed_correct,
                                        "attributed_accuracy_over_all_labeled": attributed_accuracy},
            "recorded_rules_comparison": {"paired": len(rules_comparison),
                                          "rules_accuracy": fraction([row["rules_baseline"]["correct_layer"] for row in rules_comparison]),
                                          "pipeline_accuracy": fraction([row["correct_layer"] for row in rules_comparison])},
            "origins": {origin: sum(row["origin"] == origin for row in rows)
                        for origin in ("recorded", "public_experiment", "fixture")}, "cases": rows}


def main():
    parser = argparse.ArgumentParser(description="Replay a labeled OpsDesk pilot suite without querying production monitoring.")
    parser.add_argument("--dataset", type=Path, required=True, help="One manifest file or a directory of downloaded manifests.")
    parser.add_argument("--remote", action="store_true", help="Send the pre-redacted replay prompts to the approved model.")
    parser.add_argument("--out", type=Path, help="Save the complete report to a new local file.")
    args = parser.parse_args()
    try:
        model = configured_model() if args.remote else None
        if args.remote and model is None:
            raise ValueError("模型回放需要配置公司批准的模型接口。")
        dataset, directory = load_dataset(args.dataset)
        report = evaluate(dataset, directory, model)
        if args.out:
            with args.out.open("x", encoding="utf-8") as result:
                json.dump(report, result, ensure_ascii=False, indent=2)
                result.write("\n")
    except ValidationError as error:
        parser.error("、".join(".".join(map(str, item["loc"])) + " " + item["msg"]
                              for item in error.errors(include_input=False)))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    headline = {key: value for key, value in report.items() if key != "cases"}
    headline["cases"] = [{key: value for key, value in row.items() if key not in ("report", "timeline", "review")}
                         for row in report["cases"]]
    print(json.dumps(headline, ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "insufficient_samples": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
