"""Measure routing using labeled native alerts and the team service catalog."""

import argparse
import json
from pathlib import Path
from time import time
from typing import Literal

from pydantic import Field, ValidationError

from .pilot import Catalog, Config
from .team_routing import alert_identity, alert_status, native_batch, route_alert, routing_labels

MIN_RECORDED = 100
MIN_CORRECT = 0.98


class LabeledAlert(Config):
    id: str = Field(min_length=1, max_length=160)
    receiver: str = Field(min_length=1, max_length=64)
    origin: Literal["recorded", "fixture"]
    envelope: dict
    expected_scope: str | None


class Dataset(Config):
    cases: list[LabeledAlert] = Field(min_length=1)


def evaluate_routing(dataset, catalog):
    receivers = {receiver.id: receiver for receiver in catalog.alert_receivers}
    scopes = {scope.id for scope in catalog.services}
    used_ids, used_events = set(), set()
    records = []
    checked_at = time()
    for case in dataset.cases:
        receiver = receivers.get(case.receiver)
        if not receiver or case.expected_scope is not None and case.expected_scope not in scopes:
            raise ValueError(f"样本 {case.id} 的接收器或预期服务未登记。")
        alerts, _ = native_batch(receiver, case.envelope)
        if len(alerts) != 1:
            raise ValueError(f"样本 {case.id} 必须恰好包含一条告警。")
        alert, = alerts
        phase = alert_status(alert, checked_at)
        if phase in ("test", "invalid") and (case.origin == "recorded" or case.expected_scope):
            raise ValueError(f"样本 {case.id} 不能用测试或无效通知代表已记录的实际告警。")
        key, _ = alert_identity(receiver, alert)
        if case.id in used_ids or key in used_events:
            raise ValueError(f"样本 {case.id} 重复，同一次告警只计算一次。")
        used_ids.add(case.id)
        used_events.add(key)
        status, scope = (phase, None) if phase in ("test", "invalid") else (
            route_alert(receiver, routing_labels(receiver, alert["labels"])))
        records.append({"id": case.id, "origin": case.origin, "status": status, "scope": scope,
                        "expected_scope": case.expected_scope, "correct": scope == case.expected_scope})

    recorded = [row for row in records if row["origin"] == "recorded"]
    positives = [row for row in recorded if row["expected_scope"] is not None]
    rate = sum(row["correct"] for row in positives) / len(positives) if positives else None
    misroutes = [row["id"] for row in records if row["scope"] and not row["correct"]]
    wrong_environments = [row["id"] for row in records if row["scope"] and row["expected_scope"]
                          and row["scope"].split("/")[1] != row["expected_scope"].split("/")[1]]
    status = ("failed" if misroutes else "insufficient_samples" if len(recorded) < MIN_RECORDED or rate is None
              else "passed" if rate >= MIN_CORRECT else "failed")
    return {"status": status, "recorded_cases": len(recorded), "recorded_positive_cases": len(positives),
            "recorded_correct_match_rate": rate, "minimum_recorded": MIN_RECORDED, "minimum_correct": MIN_CORRECT,
            "misroutes": misroutes, "cross_environment_misroutes": wrong_environments, "cases": records}


def main():
    parser = argparse.ArgumentParser(description="Evaluate alert routing without contacting monitoring systems.")
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    args = parser.parse_args()
    try:
        dataset = Dataset.model_validate_json(args.dataset.read_text(encoding="utf-8-sig"))
        catalog = Catalog.model_validate_json(args.catalog.read_text(encoding="utf-8-sig"))
        report = evaluate_routing(dataset, catalog)
    except ValidationError as error:
        parser.error("、".join(".".join(map(str, item["loc"])) + " " + item["msg"]
                              for item in error.errors(include_input=False)))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "insufficient_samples": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
