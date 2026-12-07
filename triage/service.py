"""Shared investigation service and snapshot input validation."""

import os
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent import configured_model, investigate
from .cases import METRICS, Case, Metric
from .memory import IncidentStore

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_QUESTION = "请比较当前窗口和基线，定位瓶颈并给出下一步验证建议。"


def open_store() -> IncidentStore:
    path = Path(os.environ.get("TRIAGE_DB", ROOT / ".local" / "incidents.sqlite3"))
    return IncidentStore(path)


class ModelUnavailable(ValueError):
    pass


def diagnose_case(case: Case, question: str, mode: Literal["local", "model"], store: IncidentStore) -> dict:
    question = question.strip()
    if not 1 <= len(question) <= 600:
        raise ValueError("调查问题需要包含 1 到 600 个字符。")
    model = configured_model() if mode == "model" else None
    if mode == "model" and model is None:
        raise ModelUnavailable("请配置 TRIAGE_MODEL 和 TRIAGE_API_KEY，或使用本地规则。")
    result = investigate(case, question, model, store.recall(case.id))
    run_id = uuid4().hex
    store.save_run(run_id, case.id, result)
    return {"id": run_id, **result}


EVENTS = {
    "p_busy": ("worker", "P 池负载"),
    "template_change": ("deploy", "发布记录"),
    "cross_rack": ("fabric", "跨机柜的网络事件"),
    "d_kv_pressure": ("worker", "D 池抢占事件"),
}


class SnapshotMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    baseline: float = Field(ge=0)
    current: float = Field(ge=0)


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=80)
    metrics: dict[str, SnapshotMetric] = Field(min_length=1, max_length=len(METRICS))
    events: dict[str, Annotated[str, Field(min_length=1, max_length=600)]] = Field(default_factory=dict, max_length=len(EVENTS))

    @model_validator(mode="after")
    def check_fields(self):
        unknown = (set(self.metrics) - METRICS.keys()) | (set(self.events) - EVENTS.keys())
        if unknown:
            raise ValueError("未知字段 " + ", ".join(sorted(unknown)))
        for name, metric in self.metrics.items():
            if METRICS[name][1] == "%" and max(metric.baseline, metric.current) > 100:
                raise ValueError(name + " 应为 0 到 100 之间的百分比。")
        if any(not note.strip() for note in self.events.values()):
            raise ValueError("补充记录需要包含实际内容。")
        return self

    def to_case(self) -> Case:
        digest = sha256(self.model_dump_json().encode()).hexdigest()[:16]
        metrics = {key: Metric(*METRICS[key][:2], item.baseline, item.current) for key, item in self.metrics.items()}
        records: dict[str, list[tuple[str, str, str]]] = {}
        for code, detail in self.events.items():
            group, name = EVENTS[code]
            records.setdefault(group, []).append((code, name + "（导入记录）", detail))
        return Case("snapshot:" + digest, self.title, "来自文件的遥测快照", "", metrics, records)


def load_snapshot(path: Path) -> Case:
    with path.open("rb") as file:
        data = file.read(65537)
    if len(data) > 65536:
        raise ValueError("快照文件最大支持 64 KiB。")
    return Snapshot.model_validate_json(data).to_case()


