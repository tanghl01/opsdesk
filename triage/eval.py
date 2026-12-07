"""Replay labelled scenarios and measure diagnosis and citation validity."""

import json
from dataclasses import replace

from .agent import investigate
from .cases import CASES


def replay() -> dict:
    labels = {
        "prefill": "prefill_saturation",
        "cache": "prefix_cache_regression",
        "network": "kv_transfer",
        "decode": "decode_kv_pressure",
        "unknown": "insufficient",
    }
    cases = [(case, labels[case.id]) for case in CASES.values()]
    cases.append((replace(CASES["cache"], name="缓存命中下降，发布证据缺失", records={}), "insufficient"))
    results = []
    for case, expected in cases:
        result = investigate(case, case.question)
        actual = result["findings"][0]["id"] if len(result["findings"]) == 1 else result["status"]
        ids = {item["id"] for item in result["evidence"]}
        valid = bool(result["citations"]) and set(result["citations"]) <= ids
        results.append({"name": case.name, "expected": expected, "actual": actual,
                        "citations_valid": valid, "passed": actual == expected and valid,
                        "tool_calls": result["tool_calls"], "duration_ms": result["duration_ms"]})
    return {"passed": sum(case["passed"] for case in results), "total": len(results), "cases": results}


if __name__ == "__main__":
    report = replay()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(report["passed"] != report["total"])
