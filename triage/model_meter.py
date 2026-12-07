"""Scoped usage ledger for approved model calls."""

import os
from collections.abc import Mapping
from contextlib import contextmanager
from math import isfinite
from time import perf_counter
from uuid import uuid4

from openai import APIConnectionError, APIError, APITimeoutError, RateLimitError

from .team_metrics import MODEL_DURATION, MODEL_ESTIMATED_USD, MODEL_TOKENS, MODEL_UNMEASURED

OUTCOMES = {"ok": "已完成", "timeout": "超时", "rate_limited": "限流", "denied": "访问被拒绝",
            "connection_error": "连接失败", "api_error": "接口请求失败", "invalid_output": "输出未通过校验",
            "internal_error": "本地处理失败"}
PHASES = {"query_selection": "选择查询", "action_priority": "安排处置顺序"}


class ModelBudgetExceeded(ValueError):
    pass


def failure_outcome(error):
    if isinstance(error, (APITimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(error, RateLimitError) or getattr(error, "status_code", None) == 429:
        return "rate_limited"
    if getattr(error, "status_code", None) in (401, 403):
        return "denied"
    if isinstance(error, APIConnectionError):
        return "connection_error"
    if isinstance(error, APIError):
        return "api_error"
    if isinstance(error, (ValueError, TypeError, AttributeError, NotImplementedError)):
        return "invalid_output"
    return "internal_error"


def configured_rate(name):
    try:
        value = float(os.environ.get(name, ""))
        return value if isfinite(value) and value >= 0 else None
    except ValueError:
        return None


class ModelMeter:
    def __init__(self, store, flow_id, publish, limit, *, guard=None):
        self.store, self.flow_id, self.publish, self.limit = store, flow_id, publish, limit
        self.guard = guard
        self.rates = (configured_rate("TRIAGE_MODEL_INPUT_USD_PER_MTOK"),
                      configured_rate("TRIAGE_MODEL_OUTPUT_USD_PER_MTOK"))

    @contextmanager
    def __call__(self, phase, inquiry):
        identifier = uuid4().hex
        if not self.store.start_model_call(identifier, inquiry, self.flow_id, phase, self.limit, guard=self.guard):
            raise ModelBudgetExceeded("已达到本次调查的模型调用上限，按已验证的规则继续。")
        start = perf_counter()
        tokens = dict.fromkeys(("input_tokens", "output_tokens"))

        def capture(reply):
            usage = getattr(reply, "usage_metadata", None)
            if isinstance(usage, Mapping):
                for name in tokens:
                    count = usage.get(name)
                    if type(count) is int and 0 <= count < 2**63:
                        tokens[name] = count

        try:
            yield capture
        except Exception as error:
            self.record(identifier, phase, failure_outcome(error), perf_counter() - start, tokens)
            raise
        else:
            self.record(identifier, phase, "ok", perf_counter() - start, tokens)

    def record(self, identifier, phase, outcome, seconds, tokens):
        incoming, outgoing = tokens["input_tokens"], tokens["output_tokens"]
        cost = None
        if None not in (incoming, outgoing, *self.rates):
            estimate = incoming / 1_000_000 * self.rates[0] + outgoing / 1_000_000 * self.rates[1]
            if isfinite(estimate):
                cost = estimate
        self.store.finish_model_call(identifier, outcome, seconds, incoming, outgoing, cost)
        MODEL_DURATION.labels(phase, outcome).observe(seconds)
        for label, count in (("input", incoming), ("output", outgoing)):
            if count is not None:
                MODEL_TOKENS.labels(label).inc(count)
            else:
                MODEL_UNMEASURED.labels(label + "_tokens").inc()
        if cost is not None:
            MODEL_ESTIMATED_USD.labels("USD").inc(cost)
        else:
            MODEL_UNMEASURED.labels("estimated_usd").inc()
        usage = f"输入 {incoming if incoming is not None else '未报告'} · 输出 {outgoing if outgoing is not None else '未报告'} Token"
        detail = f"{PHASES[phase]} · {OUTCOMES[outcome]} · {usage}"
        if cost is not None:
            detail += f" · 估算 USD {cost:.8f}"
        else:
            detail += " · 费用未估算"
        self.publish({"role": "模型", "operation": "model_call", "detail": detail, "elapsed_ms": round(seconds * 1000, 1)})
