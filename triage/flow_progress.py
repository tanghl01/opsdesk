"""Share live terminal progress with monitors using the existing local incident database."""

import os
from contextlib import contextmanager
from time import perf_counter, time
from uuid import uuid4

from .team_metrics import FLOW_DURATION, UI_EVIDENCE_WRITTEN

TIMELINE_EVIDENCE = {"read_ops_signal", "read_ops_recovery_sample", "read_ops_probe_retry"}

def calls_read_tool(event):
    return event.get("read_started", False) or (event["role"] == "模型" and event["operation"].startswith("read_"))


def dashboard_url():
    return os.getenv("TRIAGE_DASHBOARD_URL", "http://127.0.0.1:3300/d/triage-live")


class FlowPaused(Exception):
    """The caller requested a stop at a saved workflow boundary."""


@contextmanager
def observe_flow(store, jobs, kind, display, *, scope=None, actor=None, monitor=True, measure_render=False,
                 guard=None, register=None, on_evidence_write=None):
    began = perf_counter()
    flow = uuid4().hex
    job = next(iter(jobs)) if len(jobs) == 1 else "未限定"
    state = {"id": flow, "job": job, "phase": "准备", "count": 0, "result": None}
    store.start_flow(flow, job, kind, time(), scope=scope, actor=actor, monitor=monitor,
                     guard=guard, register=register)

    def step(event, *, checkpoint=None):
        phase = event.get("phase")
        source = event.get("scope") or event.get("args", {}).get("source")
        if isinstance(source, str) and source in jobs and state["job"] != source:
            state["job"] = source
            phase = phase or state["phase"]
        if calls_read_tool(event):
            state["count"] += 1
            phase = phase or ("恢复取证" if kind == "复测" else "采集证据")
        if phase:
            state["phase"] = phase
        payload = {**event, "flow_id": flow}
        if phase:
            payload["phase"] = phase
        tracked = measure_render and event["operation"] in TIMELINE_EVIDENCE and bool(event.get("records"))
        after_commit = store.update_flow(flow, state["job"], state["phase"], "进行中", state["count"],
                                         guard=guard, event=payload, measure_render=tracked,
                                         on_event_write=on_evidence_write if tracked else None, checkpoint=checkpoint)
        if after_commit:
            after_commit()
        if tracked:
            UI_EVIDENCE_WRITTEN.inc()
        display(payload)

    outcome = "complete"
    try:
        yield step, state
    except FlowPaused:
        outcome = "paused"
        store.update_flow(flow, state["job"], state["phase"], "已暂停", state["count"], guard=guard)
        raise
    except BaseException:
        outcome = "failed"
        store.update_flow(flow, state["job"], state["phase"], "失败", state["count"], guard=guard)
        raise
    else:
        store.update_flow(flow, state["job"], "完成", "完成", state["count"], state["result"], guard=guard)
    finally:
        if scope:
            FLOW_DURATION.labels(kind, outcome).observe(perf_counter() - began)
