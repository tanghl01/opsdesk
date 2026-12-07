"""Check the configured model against OpsDesk's production tool contracts."""

import argparse
import json
from pathlib import Path
from time import perf_counter

from openai import APIError

from .agent import configured_model
from .model_meter import failure_outcome
from .ops_workflow import hypotheses, prioritize, select_probes


def check_model(model, expected_model=None):
    name = getattr(model, "model_name", None)
    result = {"kind": "model_contract_check", "source": "synthetic", "model_name": name, "checks": {}}
    if model is None:
        return {**result, "status": "not_ready", "reason": "model_not_configured"}
    if expected_model and expected_model != name:
        return {**result, "status": "not_ready", "reason": "model_name_mismatch"}

    scope = "model-check"
    evidence = [
        {"id": f"E:{index}", "probe": key, "source": scope, "baseline": baseline, "current": current}
        for index, (key, baseline, current) in enumerate((
            ("ttft", 200, 720), ("ttft_samples", 120, 120),
            ("gateway_p95", 100, 450), ("gateway_samples", 120, 120),
        ), 1)
    ]
    question = "这是一项合成验证。首字延迟和网关等待同时升高，请结合证据判断并选查引擎和 Prefill。"
    state = {"evidence": evidence, "runbooks": [], "domains": ["inference"]}
    candidates = [{"id": f"Q:{index}", "job": scope, "probe": probe}
                  for index, probe in enumerate(("engine_p95", "engine_samples", "prefill_p95", "prefill_samples"), 1)]

    def choose():
        probes, _, _ = select_probes(model, question, [], candidates, state, batch_size=2)
        return {"probes": [probe["probe"] for probe in probes]}

    def plan():
        choice = prioritize(model, question, hypotheses(state), evidence)
        return {"primary": choice.primary, "follow_up": choice.follow_up, "evidence": choice.support}

    for phase, run in (("query_selection", choose), ("action_priority", plan)):
        start = perf_counter()
        try:
            proof = run()
            check = {"status": "passed", **proof}
        except (APIError, ValueError, TypeError, AttributeError, TimeoutError, NotImplementedError) as error:
            check = {"status": "failed", "reason": failure_outcome(error)}
        result["checks"][phase] = {**check, "elapsed_ms": round((perf_counter() - start) * 1000, 1)}
        if check.get("reason") not in (None, "invalid_output"):
            break
    result["checks"].setdefault("action_priority", {"status": "skipped"})
    result["status"] = "ready" if all(check["status"] == "passed" for check in result["checks"].values()) else "not_ready"
    return result


def main():
    parser = argparse.ArgumentParser(description="Validate the configured OpsDesk model with synthetic evidence.")
    parser.add_argument("--expect-model", help="Model name approved for this pilot.")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        report = check_model(configured_model(), args.expect_model)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as output:
                output.write(text)
        print(text, end="")
    except (OSError, ValueError):
        # Configuration and provider exception bodies may contain endpoints or credentials.
        parser.exit(2, "模型检查无法执行，请核对模型配置和输出路径。\n")
    return 0 if report["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
