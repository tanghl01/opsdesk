"""Evaluate the exact team retriever against labeled incident queries without making live reads."""

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from .pilot import Catalog, Config
from .team_knowledge import TeamKnowledge

MIN_RECORDED = 60
MIN_HIT_RATE = 0.90


class LabeledQuery(Config):
    id: str = Field(min_length=1, max_length=160)
    service_id: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=600)
    origin: Literal["recorded", "fixture"]
    expected_ids: set[str] = Field(default_factory=set, max_length=30)
    forbidden_ids: set[str] = Field(default_factory=set, max_length=30)
    expect_only_public: bool = False

    @model_validator(mode="after")
    def validate_labels(self):
        if not self.expected_ids and not self.forbidden_ids and not self.expect_only_public:
            raise ValueError("每条样本至少需要预期命中或隔离校验标签。")
        if self.expected_ids & self.forbidden_ids:
            raise ValueError("同一手册不能同时标为应命中和禁止命中。")
        return self


class Dataset(Config):
    cases: list[LabeledQuery] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_samples(self):
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("样本 ID 须唯一。")
        if len({(case.service_id, " ".join(case.question.split()).casefold()) for case in self.cases}) != len(self.cases):
            raise ValueError("不允许重复计算同服务的同一查询。")
        return self


def evaluate_knowledge(dataset, catalog, knowledge):
    allowed_scopes = {scope.id for scope in catalog.services}
    records = []
    for case in dataset.cases:
        if case.service_id not in allowed_scopes:
            raise ValueError(f"样本 {case.id} 引用了目录中不存在的服务。")
        environment = case.service_id.split("/")[1]
        matches = knowledge.search(case.question, case.service_id)[:5]
        found = {item["id"] for item in matches}
        wrong_scope = {item["id"] for item in matches if item.get("private") and (
            case.expect_only_public or item.get("service_id") != case.service_id or item.get("environment") != environment
        )}
        escaped = wrong_scope | (found & case.forbidden_ids)
        records.append({"id": case.id, "origin": case.origin, "scope": case.service_id,
                        "hit_at_5": bool(found & case.expected_ids) if case.expected_ids else None,
                        "matches": [item["id"] for item in matches], "isolation_violations": sorted(escaped)})
    measured = [row["hit_at_5"] for row in records if row["origin"] == "recorded" and row["hit_at_5"] is not None]
    fixtures = [row["hit_at_5"] for row in records if row["origin"] == "fixture" and row["hit_at_5"] is not None]
    rate = sum(measured) / len(measured) if measured else None
    isolated = not any(row["isolation_violations"] for row in records)
    if not isolated:
        status = "failed"
    elif len(measured) < MIN_RECORDED:
        status = "insufficient_samples"
    else:
        status = "passed" if rate >= MIN_HIT_RATE else "failed"
    return {"status": status, "recorded_positive_cases": len(measured), "recorded_hit_at_5": rate,
            "minimum_recorded": MIN_RECORDED, "minimum_hit_at_5": MIN_HIT_RATE,
            "fixture_positive_cases": len(fixtures), "fixture_hit_at_5": sum(fixtures) / len(fixtures) if fixtures else None,
            "scoped_cases_checked": len(records), "isolation_passed": isolated, "cases": records}


class ReadOnlyDatabase:
    def __init__(self, path):
        self.uri = path.resolve().as_uri() + "?mode=ro"

    def connect(self):
        return sqlite3.connect(self.uri, uri=True, timeout=5)


def main():
    parser = argparse.ArgumentParser(description="Evaluate a read-only snapshot of the team knowledge index.")
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    try:
        cases = Dataset.model_validate_json(args.dataset.read_text(encoding="utf-8-sig"))
        catalog = Catalog.model_validate_json(args.catalog.read_text(encoding="utf-8-sig"))
        report = evaluate_knowledge(cases, catalog, TeamKnowledge(ReadOnlyDatabase(args.db), prepare=False))
    except ValidationError as error:
        parser.error("; ".join(".".join(map(str, item["loc"])) + " " + item["msg"]
                               for item in error.errors(include_input=False)))
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "insufficient_samples": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
