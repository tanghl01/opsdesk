"""Saved service scopes for local OpsDesk and their recovery contracts."""

import json
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from time import time
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, model_validator

from .ops_catalog import PROBES
from .pilot import Config, Requirement

RECOVERY_PROBES = {
    "http_502": ("http_samples", "max"),
    "http_5xx": ("http_samples", "max"),
    "http_success": ("http_samples", "min"),
    "http_p95": ("http_latency_samples", "max"),
    "ttft": ("ttft_samples", "max"),
    "engine_p95": ("engine_samples", "max"),
    "scrape": ("scrape_samples", "min"),
}


def recovery_options():
    return [{"probe": key, "title": PROBES[key].title, "unit": PROBES[key].unit,
             "sample_title": PROBES[sample].title, "direction": direction}
            for key, (sample, direction) in RECOVERY_PROBES.items()]


class RecoveryRule(Config):
    probe: str
    threshold: float = Field(ge=0)
    min_samples: int = Field(gt=0, le=1_000_000)

    @model_validator(mode="after")
    def valid(self):
        if self.probe not in RECOVERY_PROBES:
            raise ValueError("请选择目录中支持的恢复指标。")
        if PROBES[self.probe].unit == "%" and self.threshold > 100:
            raise ValueError("百分比阈值必须位于 0 到 100。")
        return self

    def requirement(self):
        sample, direction = RECOVERY_PROBES[self.probe]
        limits = {"min_value" if direction == "min" else "max_value": self.threshold}
        return Requirement(probe=self.probe, sample_probe=sample, min_samples=self.min_samples, **limits)


class ServiceSetup(Config):
    name: str = Field(min_length=1, max_length=120)
    environment: str = Field(min_length=1, max_length=60)
    cluster: str = Field(default="", max_length=80)
    owner: str = Field(min_length=1, max_length=120)
    bindings: list[str] = Field(min_length=1, max_length=12)
    primary_binding: str
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    strategy_id: str | None = None
    recovery: list[RecoveryRule] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def valid(self):
        if not all(value.strip() for value in (self.name, self.environment, self.owner)):
            raise ValueError("补齐服务名称、环境和负责人。")
        if self.primary_binding not in self.bindings or len(set(self.bindings)) != len(self.bindings):
            raise ValueError("选择一个绑定内的默认调查接入。")
        probes = [rule.probe for rule in self.recovery]
        if len(set(probes)) != len(probes):
            raise ValueError("同一恢复指标只能配置一条规则。")
        if len({key for probe in probes for key in (probe, RECOVERY_PROBES[probe][0])}) > 9:
            raise ValueError("必验指标和采样指标共支持九项。")
        return self


class DeskServices:
    def __init__(self, store):
        self.store = store
        with closing(store.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS desk_service (id TEXT PRIMARY KEY, scope_key TEXT UNIQUE, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS desk_service_binding (binding_id TEXT PRIMARY KEY, service_id TEXT NOT NULL)")

    def list(self):
        with closing(self.store.connect()) as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data FROM desk_service ORDER BY scope_key")]

    def get(self, identifier):
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT data FROM desk_service WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise HTTPException(404, "服务不存在。")
        return json.loads(row[0])

    def match(self, binding_id):
        if not binding_id:
            return None
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT service.data FROM desk_service_binding AS map JOIN desk_service AS service "
                             "ON service.id=map.service_id WHERE map.binding_id=?", (binding_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def attach(self, service_id, binding_id):
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM desk_service WHERE id=?", (service_id,)).fetchone()
            if not row or not db.execute("SELECT 1 FROM desk_binding WHERE id=?", (binding_id,)).fetchone():
                raise HTTPException(404, "服务或监控接入已不存在，请刷新后重试。")
            data = json.loads(row[0])
            owner = db.execute("SELECT service_id FROM desk_service_binding WHERE binding_id=?", (binding_id,)).fetchone()
            if owner:
                if owner[0] == service_id:
                    return data
                raise HTTPException(409, "该接入已绑定其他服务，请在服务目录核对归属。")
            if len(data["bindings"]) >= 12:
                raise HTTPException(422, "该服务已达到 12 个监控接入的上限。")
            data["bindings"].append(binding_id)
            data["updated"] = time()
            db.execute("INSERT INTO desk_service_binding VALUES (?,?)", (binding_id, service_id))
            db.execute("UPDATE desk_service SET data=? WHERE id=?", (json.dumps(data), service_id))
            return data

    def save(self, item, identifier=None):
        saved_id = identifier or uuid4().hex
        text_fields = {field: getattr(item, field).strip() for field in ("name", "environment", "cluster", "owner")}
        scope_key = json.dumps([text_fields[field].casefold() for field in ("name", "environment", "cluster")])
        data = {**item.model_dump(), **text_fields, "id": saved_id, "updated": time()}
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if identifier and db.execute("SELECT 1 FROM desk_service WHERE id=?", (identifier,)).fetchone() is None:
                raise HTTPException(404, "服务不存在。")
            if db.execute("SELECT 1 FROM desk_service WHERE scope_key=? AND id<>?", (scope_key, saved_id)).fetchone():
                raise HTTPException(409, "这个服务与环境、集群组合已存在。")
            selected = json.dumps(item.bindings)
            found = db.execute("SELECT COUNT(*) FROM desk_binding WHERE id IN (SELECT value FROM json_each(?))",
                               (selected,)).fetchone()[0]
            if found != len(item.bindings):
                raise HTTPException(422, "所选接入有缺失，请刷新列表。")
            if db.execute("SELECT 1 FROM desk_service_binding WHERE service_id<>? AND "
                          "binding_id IN (SELECT value FROM json_each(?))", (saved_id, selected)).fetchone():
                raise HTTPException(409, "已有其他服务使用其中一个接入，请用独立服务范围的接入。")
            deps = set(item.dependencies)
            if saved_id in deps or not deps <= {row[0] for row in db.execute("SELECT id FROM desk_service")}:
                raise HTTPException(422, "上游或下游服务不存在，或包含当前服务。")
            db.execute("INSERT INTO desk_service VALUES (?,?,?) ON CONFLICT(id) DO UPDATE "
                       "SET scope_key=excluded.scope_key,data=excluded.data", (saved_id, scope_key, json.dumps(data)))
            db.execute("DELETE FROM desk_service_binding WHERE service_id=?", (saved_id,))
            db.executemany("INSERT INTO desk_service_binding VALUES (?,?)", [(key, saved_id) for key in item.bindings])
        return data


@dataclass(frozen=True)
class DeskScope:
    """The same evidence and recovery interface as the team service scope."""

    id: str
    sources: dict
    recovery: list[Requirement]

    def default_metrics(self):
        return self.sources["prometheus"]

    def metric_bindings(self):
        return {"default": self.default_metrics()}

    def resolved_metric_probes(self):
        return {}

    def required_probes(self):
        return list(dict.fromkeys(key for rule in self.recovery for key in (rule.probe, rule.sample_probe)))

    def revision(self):
        document = {"rules": [rule.model_dump() for rule in self.recovery],
                    "labels": self.sources["prometheus"].labels}
        return sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[:16]


def scope_for(service, host, labels, additional):
    host.labels = labels
    return DeskScope("desk/" + service["id"], {"prometheus": host, **additional},
                     [RecoveryRule.model_validate(row).requirement() for row in service["recovery"]])
