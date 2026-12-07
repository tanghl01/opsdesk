"""Local workbench for signed alert intake and read-only investigations."""

import base64
import binascii
import hashlib
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager, closing
from functools import partial
from hmac import compare_digest
from threading import BoundedSemaphore, Thread
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .agent import configured_model
from .desk_coverage import coverage, signal_coverage
from .desk_settings import DeskSettings, MarkdownPreview, RunbookBatch, Search, TYPES, Workspace, env_key
from .desk_sources import (
    ALERTS, CONNECTORS, METRICS, HostConfig, alert_topic, catalog, generic_example, host_for,
    live_for, seal, selector_for, source_url, validate_url,
)
from .desk_setup import GUIDES, AlertMapping, inspect_events, label_filters, metric_filters, sample
from .desk_services import DeskServices, ServiceSetup, recovery_options, scope_for
from .flow_progress import FlowPaused, dashboard_url, observe_flow
from .model_meter import OUTCOMES, PHASES
from .ops_catalog import PROBES
from .ops_hypotheses import verify_batch
from .ops_sources import collect, instance_retry_windows, optional_read
from .ops_workflow import hypotheses, investigate_ops, measurements, refresh_ops_report, verify_ops
from .pilot_model_check import check_model
from .pilot_recovery import checked_contract, confirm_recovery
from .prometheus import duration_seconds
from .redaction import redact
from .session import requested_time
from .team_evidence import lookup_retry, merge_row

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
WORKERS = BoundedSemaphore(4)
COVERAGE_WORKERS = BoundedSemaphore(2)
LOGGER = logging.getLogger(__name__)
METRIC_SIGNALS = {"up", "http_requests_total", "vllm:time_to_first_token_seconds_count", "node_cpu_seconds_total"}
FINISHED = ("complete", "human", "failed")
RESET_VERIFY = {"verification_id": None, "recovery_status": None, "verification_anchor": None,
                "verification_samples": {}, "resume_work": None}


class Integration(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    job: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=3, max_length=160)
    alert_source: str = "grafana"
    metric_source: str = "prometheus"
    host: HostConfig | None = None
    connectors: dict[str, HostConfig] = Field(default_factory=dict, max_length=3)
    auto_investigate: bool = True
    use_model: bool = True
    delivery: str = "auto"
    webhook_auth: str = "bearer"
    extra_labels: list[str] = Field(default_factory=list, max_length=8)
    mapping: AlertMapping | None = None
    metric_signal: str = "up"
    metric_labels: list[str] = Field(default_factory=list, max_length=8)
    webhook_base: str = Field(default="", max_length=500)


class Preview(BaseModel):
    payload: str = Field(min_length=1, max_length=160_000)


class InvestigationScope(BaseModel):
    job: str = Field(default="", max_length=120)
    binding_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    service_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    window: str | None = None
    strategy_id: str | None = None
    at: str | None = None


class Investigation(InvestigationScope):
    question: str = Field(min_length=1, max_length=600)
    model: bool = True


class CoverageRequest(InvestigationScope):
    question: str = Field(default="", max_length=600)


class Action(BaseModel):
    action: str
    note: str = Field(default="", max_length=500)
    changed_at: str | None = None
    evidence_id: str | None = Field(default=None, max_length=120)


def verify_available(data, investigation):
    if data.get("changed_at") is None or not investigation:
        return None
    return max(investigation["anchor"], data["changed_at"]) + investigation["window_seconds"]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def probe(host, job=None, signal="up", labels=None):
    live = None
    try:
        live = live_for(host, "5m", None, job)
        selectors = labels or ({"job": job} if job else {})
        selector = "{" + ",".join(f"{name}={json.dumps(value)}" for name, value in selectors.items()) + "}" if selectors else ""
        with live.http.stream("GET", live.url + "/api/v1/query",
                              params={"query": "count by(job) (" + signal + selector + ")", "timeout": "4s"}) as answer:
            if answer.status_code in (401, 403):
                return {"state": "denied", "status": answer.status_code, "jobs": []}
            answer.raise_for_status()
            raw = bytearray()
            for chunk in answer.iter_bytes():
                raw.extend(chunk)
                if len(raw) > 512_000:
                    return {"state": "unavailable", "jobs": []}
        payload = json.loads(raw)
        if payload.get("status") != "success" or payload["data"]["resultType"] != "vector":
            return {"state": "unavailable", "jobs": []}
        jobs = sorted({row.get("metric", {}).get("job", "") for row in payload["data"]["result"]} - {""})
        return {"state": "ready" if jobs else "empty", "jobs": jobs[:150], "signal": signal}
    except httpx.HTTPStatusError as error:
        return {"state": "unavailable", "status": error.response.status_code, "jobs": []}
    except httpx.TimeoutException:
        return {"state": "unavailable", "reason": "timeout", "jobs": []}
    except httpx.ConnectError:
        return {"state": "unavailable", "reason": "connect", "jobs": []}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {"state": "unavailable", "jobs": []}
    finally:
        if live:
            live.close()


class Desk:
    def __init__(self, store):
        self.store = store
        self.services = DeskServices(store)
        self.settings = DeskSettings(store)
        with closing(store.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS desk_binding (id TEXT PRIMARY KEY, secret TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS desk_incident (id TEXT PRIMARY KEY, alert_key TEXT UNIQUE, data TEXT NOT NULL)")

    def prepare_binding(self, item, previous):
        def saved_host(profile, old):
            if profile is None:
                return None
            if profile.auth != "none" and not profile.secret.strip():
                retained = old and old.get("sealed") and all(
                    getattr(profile, field) == old.get(field) for field in ("address", "auth", "username", "tenant"))
                if not retained:
                    raise HTTPException(422, "填写此主机只读账号的密码或令牌。")
                return {**profile.model_dump(exclude={"secret"}), "sealed": old["sealed"]}
            return seal(profile, self.store.path.parent)

        return {**item.model_dump(exclude={"host", "connectors"}), "received": None, "metrics": None,
                "setup_revision": uuid4().hex, "delivery_evidence": {},
                "host": saved_host(item.host, previous.get("host")),
                "connectors": {kind: saved_host(host, previous.get("connectors", {}).get(kind))
                               for kind, host in item.connectors.items()}}

    def create_binding(self, item):
        key, token = uuid4().hex, secrets.token_urlsafe(32)
        data = {**self.prepare_binding(item, {}), "id": key, "created": time()}
        with closing(self.store.connect()) as db, db:
            db.execute("INSERT INTO desk_binding VALUES (?,?,?)", (key, digest(token), json.dumps(data)))
        return {**self.public_binding(data), **({"token": token} if item.alert_source != "manual" else {})}

    def public_binding(self, data):
        def profile(item):
            return {**{key: value for key, value in item.items() if key != "sealed"},
                    "has_secret": bool(item.get("sealed"))} if item else None

        source = data.get("alert_source", "grafana")
        transport = delivery_for(data)
        filters = label_filters(data["label"], data.get("extra_labels", []))
        return {**data, "alert_source": source, "metric_source": data.get("metric_source", "prometheus"),
                "delivery": transport, "webhook_auth": data.get("webhook_auth", "bearer"),
                "host": profile(data.get("host")),
                "connectors": {key: profile(item) for key, item in data.get("connectors", {}).items()},
                "template": generic_example(data["label"], test=False, filters=filters) if transport == "template" else None,
                "test_template": generic_example(data["label"], test=True, filters=filters) if transport == "template" else None,
                "sample": sample(source, filters, transport)}

    def rows(self, table):
        # Table identifiers are fixed by the two internal callers.
        with closing(self.store.connect()) as db:
            rows = db.execute(f"SELECT data FROM {table} ORDER BY rowid DESC LIMIT 80").fetchall()
        return [json.loads(row[0]) for row in rows]

    def get(self, table, key):
        with closing(self.store.connect()) as db:
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
        if not row:
            raise HTTPException(404, "找不到记录。")
        return json.loads(row[0])

    def update(self, table, key, update, allowed=None):
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
            if not row:
                raise HTTPException(404, "找不到记录。")
            data = json.loads(row[0])
            if allowed is not None and data["state"] not in allowed:
                raise HTTPException(409, "事件状态已变化，请刷新后再操作。")
            data.update(update(data) if callable(update) else update)
            db.execute(f"UPDATE {table} SET data=? WHERE id=?", (json.dumps(data), key))
        return data

    def receive(self, binding, body):
        provider = binding.get("alert_source", "grafana")
        if provider == "manual":
            raise HTTPException(404, "此接入仅用于手动调查。")
        rows, matches, valid, state = inspect(binding, body)
        test = False
        accepted = []
        service = self.services.match(binding["id"])
        matched_incident = None
        for alert in valid:
            labels = alert["labels"]
            if labels.get("opsdesk_test") == "true":
                test = True
                continue
            phase, start = alert["status"], alert["start"]
            if start is None or phase not in ("firing", "resolved"):
                continue
            title = redact(str(labels.get("alertname") or "监控告警"))[:180]
            fingerprint = str(alert.get("fingerprint") or json.dumps(labels, sort_keys=True))[:1000]
            alert_key = digest(f"{binding['id']}:{fingerprint}:{start}")
            if phase == "resolved":
                with closing(self.store.connect()) as db:
                    existing = db.execute("SELECT id FROM desk_incident WHERE alert_key=?", (alert_key,)).fetchone()
                if existing:
                    self.update("desk_incident", existing[0], {"alert_status": "resolved"})
                continue
            target = service["name"] if service else binding["job"]
            question = f"调查 {target} 的告警「{title}」，核对{alert_topic(title)}，定位异常与处置方向。"
            incident, _ = self.record_alert(binding, service, start, title, question, alert_key)
            accepted.append(incident["id"])
            if service and (incident.get("service") or {}).get("id") == service["id"]:
                matched_incident = incident["id"]
        receipt = {"at": time(), "matched": bool(matches), "test": test, "validation": state,
                   "count": len(rows), "valid": len(valid)}

        def received(current):
            if current.get("setup_revision") != binding.get("setup_revision"):
                return {}
            evidence = dict(current.get("delivery_evidence") or {})
            if service and evidence.get("service") != service["id"]:
                evidence = {"service": service["id"]}
            if service and test:
                evidence["test_at"] = receipt["at"]
            if matched_incident:
                evidence.update(live_at=receipt["at"], event=matched_incident)
            return {"received": receipt, "delivery_evidence": evidence}

        self.update("desk_binding", binding["id"], received)
        if state in ("format", "fields"):
            raise HTTPException(422, "告警格式或事件字段不符合接入设置，请在页面预览请求体。")
        if accepted:
            self.dispatch_alerts()
        return {"received": True, "matched": bool(matches), "test": test, "incidents": accepted}

    def record_alert(self, receiver, service, start, title, question, alert_key):
        provider = receiver.get("alert_source", "grafana")
        metric_binding = self.get("desk_binding", service["primary_binding"]) if service else receiver
        intake = {
            "provider": provider, "receiver_id": receiver["id"], "receiver": receiver["name"],
            "matched_labels": label_filters(receiver["label"], receiver.get("extra_labels", [])),
            "started_at": start, "match": "service" if service else "unassigned",
            "metric_binding": metric_binding["name"] if service else None,
        }
        return self.new_incident(
            metric_binding["job"], question, title, alert_key=alert_key, source=ALERTS[provider][0],
            binding_id=metric_binding["id"], service=service, intake=intake, metric_binding=metric_binding,
            auto_pending=bool(service and receiver.get("auto_investigate", True)),
            model=receiver.get("use_model", True),
        )

    def new_incident(self, job, question, title, *, started=None, alert_key=None, source="手动调查",
                     binding_id=None, window=None, service=None, strategy_id=None,
                     intake=None, metric_binding=None, auto_pending=False, model=None):
        now = time()
        strategy = self.settings.strategy(strategy_id, service)
        window, _ = self.investigation_window(window, strategy)
        if intake:
            started = min(now, intake["started_at"] + duration_seconds(window))
        data = {"id": uuid4().hex, "job": job, "question": question, "title": title, "source": source,
                "created": now, "anchor": started if started is not None else now, "state": "queued",
                "updated": now, "flow_ids": [], "result_id": None, "checkpoint": None, "notes": [],
                "binding_id": binding_id, "window": window, "strategy": strategy}
        if binding_id:
            binding = metric_binding or self.get("desk_binding", binding_id)
            data["metric_labels"] = binding.get("metric_labels", [])
        if intake:
            data.update(intake=intake, auto_pending=auto_pending, model=model,
                        metric_address=(metric_binding.get("host") or {}).get("address") or source_url())
            if not service:
                data["message"] = "此告警的接入尚未绑定服务。关联服务后，可从服务目录手动发起调查。"
        if service:
            data["service"] = {key: service[key] for key in ("id", "name", "environment", "cluster", "owner", "recovery")}
        with closing(self.store.connect()) as db, db:
            inserted = db.execute("INSERT OR IGNORE INTO desk_incident VALUES (?,?,?)",
                                  (data["id"], alert_key, json.dumps(data))).rowcount
            if not inserted:
                row = db.execute("SELECT data FROM desk_incident WHERE alert_key=?", (alert_key,)).fetchone()
                return json.loads(row[0]), False
        return data, True

    @staticmethod
    def investigation_window(window, strategy):
        window = window or strategy.get("window", "5m")
        offset = strategy.get("baseline_offset")
        try:
            seconds = duration_seconds(window)
            if offset and duration_seconds(offset) < seconds:
                raise ValueError("调查窗口超过策略设置的基线偏移，请缩短调查窗口或调整策略。")
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return window, offset

    def resolve_target(self, item):
        job = item.job.strip()
        service = self.services.get(item.service_id) if item.service_id else self.services.match(item.binding_id)
        binding_id = item.binding_id or (service["primary_binding"] if service else None)
        if service and binding_id not in service["bindings"]:
            raise HTTPException(422, "所选接入不属于此服务。")
        binding = self.get("desk_binding", binding_id) if binding_id else {}
        if binding:
            if job and job != binding["job"]:
                raise HTTPException(422, "调查须沿用接入配置限定的目标 job。")
            job = binding["job"]
        if not job:
            raise HTTPException(422, "请指定服务或 Prometheus job。")
        return job, binding, service

    def query_setup(self, data):
        binding = self.get("desk_binding", data["binding_id"]) if data.get("binding_id") else {}
        if binding and binding["job"] != data["job"]:
            raise ValueError("接入的服务范围已更改，请基于新范围发起调查。")
        if data.get("metric_labels", []) != binding.get("metric_labels", []):
            raise ValueError("指标匹配标签已更改，请按新范围发起调查。")
        service = self.services.match(binding.get("id")) if data.get("service") else None
        if data.get("service") and (not service or service["id"] != data["service"]["id"]):
            raise ValueError("此监控接入的服务归属已变化，请从服务目录重新发起调查。")
        host = host_for(binding.get("host"), self.store.path.parent)
        additional = {kind: host_for(settings, self.store.path.parent, kind)
                      for kind, settings in binding.get("connectors", {}).items()}
        filters = metric_filters(data["job"], data.get("metric_labels", []))
        scope = scope_for(service, host, filters, additional) if service else None
        return binding, host, filters, additional, scope

    def start(self, identifier, *, allowed, model=None, verify=None, evidence_id=None):
        if not WORKERS.acquire(blocking=False):
            current = self.get("desk_incident", identifier)
            message = "调查并发已满，等待自动启动。" if current.get("auto_pending") else "调查并发已满，可稍后重试。"
            self.update("desk_incident", identifier, {"message": message}, allowed)
            return False
        try:
            def begin(current):
                next_state = "verifying" if verify else "retrying" if evidence_id else "running"
                return {"state": next_state, "return_state": current["state"] if evidence_id else None,
                        "updated": time(), "message": "", "auto_pending": False,
                        "handoff": False, "model": current.get("model", True) if model is None else model}

            if verify:
                current = self.get("desk_incident", identifier)
                prior = self.store.get_run(current["result_id"]) if current.get("result_id") else None
                _, host, _, _, scope = self.query_setup(current)
                ready = verify_available(current, prior)
                if not scope or not prior or ready is None:
                    raise ValueError("先完成已登记服务的调查，并记录处置完成时间。")
                if (prior.get("catalog_revision") != scope.revision() or prior.get("pilot_scope") != scope.id
                        or prior.get("prometheus_url") != host.url()):
                    raise ValueError("服务范围、接入或验收策略已变更，请重新调查。")
                checked_contract(scope, prior)
                anchor = current.get("verification_anchor") if verify != "new" else int(time() * 1000) / 1000
                if anchor is None or anchor < ready:
                    raise ValueError("处置后尚未形成一个完整调查窗口，暂不能复测。")
                saved = current.get("verification_samples") or {}
                if verify == "retry" and not (current.get("verification_id") and any(
                        row.get("current") is None for row in saved.values())):
                    raise ValueError("本轮没有可补采的缺测读数，可在下个完整窗口重新复测。")
                samples = {} if verify == "new" else {key: row for key, row in saved.items()
                            if verify == "resume" or row.get("current") is not None}

                def begin_verify(data):
                    if any(data.get(key) != current.get(key) for key in
                           ("result_id", "changed_at", "verification_id", "verification_anchor", "resume_work")):
                        raise HTTPException(409, "调查或处置时间已变化，请刷新后重试。")
                    return {**begin(data), "verification_id": None, "recovery_status": None,
                            "verification_anchor": anchor, "verification_samples": samples, "resume_work": "verify"}

                data = self.update("desk_incident", identifier, begin_verify, allowed)
            else:
                data = self.update("desk_incident", identifier, begin, allowed)
            worker = Thread(target=self._run, args=(data, verify, evidence_id), daemon=True, name="opsdesk-workflow")
            worker.start()
            return True
        except BaseException:
            WORKERS.release()
            raise

    def dispatch_alerts(self):
        with closing(self.store.connect()) as db:
            pending = db.execute("SELECT id FROM desk_incident "
                                 "WHERE json_extract(data,'$.state')='queued' AND json_extract(data,'$.auto_pending')=1 "
                                 "ORDER BY rowid LIMIT 4").fetchall()
        for (identifier,) in pending:
            try:
                if not self.start(identifier, allowed=("queued",)):
                    break
            except HTTPException as error:
                if error.status_code != 409:
                    raise

    def _run(self, data, verify, evidence_id):
        identifier = data["id"]
        live = None

        def control(checkpoint):
            current = self.update("desk_incident", identifier, {"checkpoint": checkpoint, "updated": time()})
            if current["state"] == "pausing":
                raise FlowPaused()

        try:
            binding, host, filters, additional, scope = self.query_setup(data)
            reader = partial(collect, source_bindings=additional, metric_labels=filters)
            if evidence_id:
                if not scope:
                    raise ValueError("请先在服务目录中登记此取证范围。")
                self.retry_evidence(data, evidence_id, scope, host, reader)
                return
            saved = self.store.get_inquiry(data["checkpoint"]) if data["checkpoint"] else None
            prior = self.store.get_run(data["result_id"]) if verify else None
            context = (saved or {}).get("context", {})
            if verify and not prior:
                raise ValueError("请先完成调查，再验证恢复。")
            intake = data.get("intake")
            extra_sources = [key for key, kind in (("logs", "loki"), ("traces", "tempo"), ("changes", "grafana"))
                             if kind in additional]
            options = {"scope": scope, "authorize": lambda: True, "reader": reader}
            address = (prior or {}).get("prometheus_url") or context.get("url") or data.get("metric_address") or host.url()
            if address != host.url():
                raise ValueError("Prometheus 连接配置已变动，请重新发起调查。")
            window = context.get("window") or (prior or {}).get("window_seconds") or duration_seconds(data.get("window", "5m"))
            strategy = data.get("strategy", {})
            offset = context.get("offset") or (prior or {}).get("baseline_offset_seconds") or (
                duration_seconds(strategy["baseline_offset"]) if strategy.get("baseline_offset") else None)
            live = live_for(host, f"{window}s", f"{offset}s" if offset else None, data["job"],
                            anchor=data["verification_anchor"] if verify else data["anchor"])

            first_evidence = data.get("first_evidence_at")

            def evidence_written(event):
                nonlocal first_evidence
                if first_evidence or event["operation"] != "read_ops_signal":
                    return
                if any(row.get("current") is not None for row in event.get("records", ())):
                    first_evidence = time()
                    self.update("desk_incident", identifier, {"first_evidence_at": first_evidence})

            with observe_flow(self.store, {data["job"]: "ops"}, "复测" if verify else "调查", evidence_written) as (step, flow):
                self.update("desk_incident", identifier, {"flow_ids": [*data["flow_ids"], flow["id"]]})
                if verify:
                    samples = dict(data["verification_samples"])

                    def save_sample(row=None):
                        if row:
                            samples[row["id"]] = row
                        current = self.update("desk_incident", identifier,
                                              {"verification_samples": samples, "updated": time()})
                        if current["state"] == "pausing":
                            raise FlowPaused()

                    result = verify_ops("/verify", live, prior, data["changed_at"], self.store, step,
                                        sample_control=save_sample, saved_samples=samples, **options)
                else:
                    if intake and not saved:
                        signal = signal_coverage(live, binding.get("metric_signal", "up"), filters)
                        check = {"signal": signal, "address": host.url(), "labels": filters, "checked_at": time(),
                                 "current": [live.anchor - live.window, live.anchor],
                                 "baseline": [live.anchor - live.offset - live.window, live.anchor - live.offset]}
                        self.update("desk_incident", identifier, {"intake_coverage": check, "updated": time()})
                        step({"role": "取证员", "operation": "alert_prometheus_coverage", "read_started": True,
                              "phase": "告警取证",
                              "detail": signal.get("detail") or
                              f"{signal['metric']} · 调查窗 {signal['series']} 条序列，基线窗 {signal['baseline_series']} 条序列"})
                    planner = None
                    if data.get("model") and strategy.get("model_mode") != "rules":
                        planner = (self.settings.build_model(strategy["model_id"])
                                   if strategy.get("model_id") else configured_model())
                    result = investigate_ops(planner, data["question"], live, self.store,
                                             step, saved["id"] if saved else None, checkpoint_control=control,
                                             extra_sources=extra_sources, max_rounds=strategy.get("rounds", 4),
                                             batch_size=strategy.get("batch_size", 3),
                                             commit_evidence=step,
                                             search=partial(self.settings.search, strategy=strategy,
                                                            service=data.get("service")), **options)
                flow["result"] = result["id"]
                step({"role": "结论", "operation": "report", "detail": result["conclusion"],
                      "recovery_status": result.get("recovery_status"), "recommendations": result["recommendations"]})
            summary = {"state": "complete", "updated": time(), "checkpoint": None, "resume_work": None, "handoff": False}
            summary.update({"verification_id": result["id"], "recovery_status": result.get("recovery_status")}
                           if verify else {"result_id": result["id"]})
            self.update("desk_incident", identifier, summary)
        except FlowPaused:
            current = self.get("desk_incident", identifier)
            self.update("desk_incident", identifier,
                        {"state": "human" if current.get("handoff") else "paused", "updated": time(), "handoff": False},
                        ("pausing",))
        except Exception as error:
            LOGGER.exception("OpsDesk read-only flow failed")
            message = str(error) if isinstance(error, ValueError) else "调查中断，可从最近的已保存步骤继续。"
            self.update("desk_incident", identifier, {"state": data["return_state"] if evidence_id else "failed",
                        "updated": time(), "message": message})
        finally:
            try:
                if live:
                    live.close()
            finally:
                WORKERS.release()
                try:
                    self.dispatch_alerts()
                except Exception:
                    LOGGER.exception("Could not dispatch queued alert investigations")

    def retry_evidence(self, data, evidence_id, scope, host, reader):
        identifier = data["id"]
        scoped = {**data, "scope": scope.id, "scope_revision": scope.revision()}
        with closing(self.store.connect()) as db:
            meta, context, state, original = lookup_retry(db, scoped, evidence_id)
        draft = meta["kind"] == "checkpoint"
        window = context["window" if draft else "window_seconds"]
        offset = context["offset" if draft else "baseline_offset_seconds"]
        anchor = context["anchor"]
        if (host.url() != context["url" if draft else "prometheus_url"] or original["end"] != anchor
                or original["baseline_end"] != anchor - offset):
            raise ValueError("取证连接或窗口已变化，请重新发起调查。")
        live = live_for(host, f"{window}s", f"{offset}s", data["job"], anchor=anchor)
        try:
            with observe_flow(self.store, {data["job"]: "ops"}, "单项重试", lambda _: None) as (step, flow):
                self.update("desk_incident", identifier, {"flow_ids": [*data["flow_ids"], flow["id"]]})
                step({"role": "流程", "operation": "retry_probe", "phase": "单项取证",
                      "detail": "按原窗口重新读取 " + original["title"], "read_started": True})
                probe = original["probe"]
                requests = [{"id": evidence_id, "job": scope.id, "probe": probe}]
                instance_required = any(rule.probe == probe and rule.per_instance for rule in scope.recovery)
                fresh, = reader(live, requests, anchor - offset, anchor, scope=scope, authorize=lambda: True,
                                read_baseline=probe in PROBES and original["baseline"] is None,
                                read_current=original["current"] is None,
                                instance_windows=instance_retry_windows(original, required=instance_required), retry_transient=True)
                verify_batch(requests, [fresh], end=anchor, window=window, baseline_end=anchor - offset)
                if fresh["query"] != original["query"]:
                    raise ValueError("原查询定义已变化，请使用新的调查窗口。")
                merged = merge_row(original, fresh)
                updated = merged is not original
                outcome = {"role": "取证员", "operation": "read_ops_probe_retry", "detail": merged["detail"],
                           "scope": scope.id, "records": [merged]}
                with self.store.write(immediate=True) as db:
                    saved, = db.execute("SELECT data FROM desk_incident WHERE id=?", (identifier,)).fetchone()
                    current = json.loads(saved)
                    latest, _, _, _ = lookup_retry(db, {**current, "scope": scope.id,
                                                       "scope_revision": scope.revision()}, evidence_id)
                    if current["state"] != "retrying" or latest != meta:
                        raise ValueError("原证据已更新，请刷新后重新选择。")
                    if updated:
                        rows = [merged if row["id"] == evidence_id else row for row in state["evidence"]]
                        if draft:
                            self.store.write_inquiry(db, meta["ref"], meta["revision"],
                                                     {**state, "evidence": rows, "trace": [*state["trace"], outcome]})
                        else:
                            result = refresh_ops_report(state, rows, scope, outcome)
                            db.execute("INSERT INTO runs(id,case_id,result) VALUES (?,?,?)",
                                       (result["id"], "ops:" + scope.id, json.dumps(result, ensure_ascii=False)))
                            current.update(RESET_VERIFY, result_id=result["id"])
                            flow["result"] = result["id"]
                        if not current.get("first_evidence_at") and merged.get("current") is not None:
                            current["first_evidence_at"] = time()
                    current.update(state=data["return_state"], updated=time(),
                                   message="已补齐单项证据。" if updated else "这次重试仍未取得缺失的读数。")
                    db.execute("UPDATE desk_incident SET data=? WHERE id=?", (json.dumps(current), identifier))
                step(outcome)
        finally:
            live.close()


def delivery_for(binding):
    explicit = binding.get("delivery", "auto")
    return ALERTS[binding.get("alert_source", "grafana")][2] if explicit == "auto" else explicit


def inspect(binding, body):
    mapping = AlertMapping.model_validate(binding.get("mapping") or {})
    filters = label_filters(binding["label"], binding.get("extra_labels", []))
    return inspect_events(body, binding.get("alert_source", "grafana"), delivery_for(binding), mapping, filters)


def webhook_token(request, mode):
    if mode == "header":
        return request.headers.get("x-opsdesk-token", "")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if mode == "basic" and scheme.lower() == "basic":
        try:
            name, _, secret = base64.b64decode(token, validate=True).decode().partition(":")
            return secret if name == "opsdesk" else ""
        except (ValueError, UnicodeError, binascii.Error):
            return ""
    return token if mode == "bearer" and scheme.lower() == "bearer" else ""


def create_router(store):
    desk = Desk(store)

    @asynccontextmanager
    async def lifespan(_):
        if not os.getenv("TRIAGE_CATALOG"):
            desk.dispatch_alerts()
        yield

    router = APIRouter(prefix="/api/opsdesk", lifespan=lifespan)

    def guard(request):
        if (os.getenv("TRIAGE_CATALOG") or request.client is None or request.client.host not in LOOPBACK
                or request.url.hostname not in LOOPBACK):
            raise HTTPException(403, "连接管理仅在本机管理员工作台开放。")
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc.lower() != request.url.netloc.lower():
            raise HTTPException(403, "请求来源不匹配。")

    @router.get("/context")
    def context(request: Request):
        if os.getenv("TRIAGE_CATALOG"):
            links = {}
            for action in ("login", "logout"):
                path = os.getenv(f"TRIAGE_GATEWAY_{action.upper()}_PATH", "").strip()
                safe = path.startswith("/") and not path.startswith("//") and "\\" not in path
                links[f"{action}_path"] = path if safe and not any(ch.isspace() for ch in path) else None
            return {"mode": "team", "dashboard": dashboard_url(), **links}
        guard(request)
        host = host_for(None, store.path.parent)
        data = catalog()
        for item in data["alerts"]:
            item["setup"], item["instruction"], item["docs"] = GUIDES[item["id"]]
        public_base = os.getenv("TRIAGE_OPSDESK_WEBHOOK_BASE", "").strip()
        if public_base:
            try:
                public_base = validate_url(public_base)
            except ValueError:
                public_base = ""
        workspace = desk.settings.workspace()
        return {"mode": "local", "dashboard": workspace["dashboard"] or dashboard_url(), "prometheus": source_url(),
                "jobs": probe(host)["jobs"], "model": bool(os.getenv("TRIAGE_MODEL") and os.getenv("TRIAGE_API_KEY")),
                "model_name": os.getenv("TRIAGE_MODEL", ""),
                "credential": "TRIAGE_PROMETHEUS_TOKEN" if os.getenv("TRIAGE_PROMETHEUS_TOKEN") else None,
                "catalog": data, "webhook_base": public_base, "settings": desk.settings.all(detailed=False),
                "default_dashboard": dashboard_url()}

    @router.get("/settings")
    def settings(request: Request):
        guard(request)
        return desk.settings.all()

    @router.post("/settings/workspace")
    def workspace(item: Workspace, request: Request):
        guard(request)
        return desk.settings.save("workspace", item, "local")

    @router.post("/settings/knowledge/search")
    def knowledge_search(item: Search, request: Request):
        guard(request)
        service = desk.services.get(item.service_id) if item.service_id else None
        strategy = desk.settings.strategy(item.strategy_id, service)
        if service and item.environment.strip() and env_key(item.environment) != env_key(service["environment"]):
            raise HTTPException(422, "检索环境须与所选服务一致。")
        return {"matches": desk.settings.search(item.question, strategy, service, item.environment),
                "strategy": strategy.get("name"),
                "scope": {"service": service["name"] if service else None,
                          "environment": service["environment"] if service else item.environment.strip()}}

    def validate_book_scope(item):
        if item.service_id:
            service = desk.services.get(item.service_id)
            if item.environment.strip() and env_key(item.environment) != env_key(service["environment"]):
                raise HTTPException(422, f"「{item.name}」的限定环境须与所选服务的环境一致。")

    @router.post("/settings/knowledge/import/preview")
    def preview_markdown(item: MarkdownPreview, request: Request):
        guard(request)
        return {"files": [file.preview() for file in item.files]}

    @router.post("/settings/knowledge/import")
    def import_markdown(item: RunbookBatch, request: Request):
        guard(request)
        for book in item.documents:
            validate_book_scope(book)
        return desk.settings.import_runbooks(item.documents)

    @router.post("/settings/models/{identifier}/test")
    def test_model(identifier: str, request: Request):
        guard(request)
        try:
            result = check_model(desk.settings.build_model(identifier))
        except (ValueError, TypeError):
            raise HTTPException(422, "模型配置无法使用，请核对地址、模型名和鉴权。") from None
        if result["status"] != "ready":
            failures = [f"{PHASES[phase]}{OUTCOMES[check['reason']]}"
                        for phase, check in result["checks"].items() if check["status"] == "failed"]
            raise HTTPException(422, "，".join(failures) or "模型配置无法使用。")
        return result

    @router.post("/settings/{kind}")
    @router.post("/settings/{kind}/{identifier}")
    def save_setting(kind: str, item: dict, request: Request, identifier: str | None = None):
        guard(request)
        schema = TYPES.get(kind)
        if not schema:
            raise HTTPException(404, "找不到该配置分类。")
        try:
            config = schema.model_validate(item)
        except ValueError as error:
            entry = error.errors(include_input=False, include_url=False)[0]
            field = ".".join(map(str, entry["loc"]))
            message = str(entry.get("ctx", {}).get("error") or entry["msg"])
            raise HTTPException(422, f"{field} · {message}" if field else message) from None
        if kind == "knowledge":
            validate_book_scope(config)
        return desk.settings.save(kind, config, identifier)

    @router.get("/bindings")
    def bindings(request: Request):
        guard(request)
        return [desk.public_binding(item) for item in desk.rows("desk_binding")]

    @router.get("/services")
    def services(request: Request):
        guard(request)
        return {"services": desk.services.list(), "recovery_options": recovery_options()}

    @router.post("/services")
    def create_service(item: ServiceSetup, request: Request):
        guard(request)
        if item.strategy_id:
            desk.settings.get("strategies", item.strategy_id)
        return desk.services.save(item)

    @router.post("/services/{identifier}")
    def save_service(identifier: str, item: ServiceSetup, request: Request):
        guard(request)
        if item.strategy_id:
            desk.settings.get("strategies", item.strategy_id)
        return desk.services.save(item, identifier)

    @router.post("/services/{identifier}/bindings/{binding_id}")
    def attach_service(identifier: str, binding_id: str, request: Request):
        guard(request)
        return desk.services.attach(identifier, binding_id)

    def validate_binding(item):
        if not item.name.strip() or not item.job.strip():
            raise HTTPException(422, "填写名称、目标 job 和有效的告警标签（键=值）。")
        if item.alert_source not in ALERTS or item.metric_source not in METRICS:
            raise HTTPException(422, "请选择受支持的告警平台和指标协议。")
        if item.metric_signal not in METRIC_SIGNALS:
            raise HTTPException(422, "请选择受支持的只读指标。")
        method = delivery_for(item.model_dump())
        defaults = ALERTS[item.alert_source][2]
        if ((defaults == "none" and method != "none") or (defaults != "none" and method not in ("native", "template", "mapping"))
                or (method == "native" and defaults != "native") or (method == "mapping" and not item.mapping)
                or item.webhook_auth not in ("bearer", "header", "basic")):
            raise HTTPException(422, "此平台的接收格式、字段映射或认证方式有误。")
        if item.metric_source != "prometheus" and item.host is None:
            raise HTTPException(422, "选择的指标平台需要填写查询主机。")
        if item.connectors.keys() - CONNECTORS.keys():
            raise HTTPException(422, "请选择可读取的附加证据源。")
        try:
            label_filters(item.label, item.extra_labels)
            metric_filters(item.job, item.metric_labels)
            if item.webhook_base:
                item.webhook_base = validate_url(item.webhook_base)
            for kind, profile in item.connectors.items():
                selector_for(kind, profile.selector)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post("/bindings")
    def bind(item: Integration, request: Request):
        guard(request)
        validate_binding(item)
        return desk.create_binding(item)

    @router.post("/bindings/{identifier}/settings")
    def save_binding(identifier: str, item: Integration, request: Request):
        guard(request)
        validate_binding(item)
        previous = desk.get("desk_binding", identifier)
        data = desk.prepare_binding(item, previous)
        keys = ("job", "host", "metric_source", "connectors", "metric_signal", "metric_labels")
        if all(data[key] == previous.get(key) for key in keys):
            data["metrics"] = previous.get("metrics")
        fields = ("alert_source", "delivery", "label", "extra_labels", "mapping", "webhook_auth", "webhook_base", "job")
        if all(data.get(key) == previous.get(key) for key in fields):
            data["received"] = previous.get("received")
        return desk.public_binding(desk.update("desk_binding", identifier, data))

    @router.post("/bindings/{identifier}/rotate")
    def rotate(identifier: str, request: Request):
        guard(request)
        token = secrets.token_urlsafe(32)
        with closing(store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM desk_binding WHERE id=?", (identifier,)).fetchone()
            if not row or json.loads(row[0]).get("alert_source") == "manual":
                raise HTTPException(404, "此接入没有告警接收凭据。")
            data = json.loads(row[0])
            data["received"] = None
            db.execute("UPDATE desk_binding SET secret=?,data=? WHERE id=?",
                       (digest(token), json.dumps(data), identifier))
        return {"token": token}

    @router.post("/bindings/{identifier}/preview")
    def preview(identifier: str, item: Preview, request: Request):
        guard(request)
        binding = desk.get("desk_binding", identifier)
        try:
            body = json.loads(item.payload)
        except ValueError as error:
            raise HTTPException(422, "请求体不是有效的 JSON。") from error
        if not isinstance(body, (dict, list)) or (isinstance(body, list) and delivery_for(binding) != "mapping"):
            raise HTTPException(422, "此接收格式需要 JSON 对象。自定义映射也支持顶层数组。")
        rows, matches, valid, state = inspect(binding, body)
        criteria = label_filters(binding["label"], binding.get("extra_labels", []))
        return {"state": state, "events": len(rows), "matched": len(matches), "qualified": len(valid),
                "examples": [{"title": str(row["labels"].get("alertname") or "")[:180],
                              "status": row["status"], "started": row["start"],
                              "identity": str(row.get("fingerprint") or "")[:180],
                              "labels": {key: str(row["labels"].get(key) or "")[:200] for key in criteria}}
                             for row in rows[:5]]}

    @router.post("/bindings/{identifier}/test")
    def test_metrics(identifier: str, request: Request):
        guard(request)
        binding = desk.get("desk_binding", identifier)
        try:
            host = host_for(binding.get("host"), store.path.parent)
            signal = binding.get("metric_signal", "up")
            additional_labels = binding.get("metric_labels", [])
            if additional_labels:
                result = probe(host, binding["job"], signal, metric_filters(binding["job"], additional_labels))
            else:
                result = probe(host, binding["job"]) if signal == "up" else probe(host, binding["job"], signal)
            checks = {}
            end = time()
            for key, kind in (("logs", "loki"), ("traces", "tempo"), ("changes", "grafana")):
                profile = binding.get("connectors", {}).get(kind)
                if profile:
                    read = optional_read(key, binding["job"], end - 300, end,
                                         binding=host_for(profile, store.path.parent, kind))
                    checks[kind] = {"state": "unavailable" if read.state == "failed" else read.state,
                                    "samples": read.samples, "detail": read.detail}
            if checks:
                result["checks"] = checks
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        def record_metrics(current):
            if current.get("setup_revision") != binding.get("setup_revision"):
                raise HTTPException(409, "检查期间接入配置已变化，请按当前配置重新查询。")
            return {"metrics": {**result, "at": time()}}

        desk.update("desk_binding", identifier, record_metrics)
        return result

    @router.post("/grafana/{identifier}")
    @router.post("/webhook/{identifier}")
    async def receive_webhook(identifier: str, request: Request):
        if os.getenv("TRIAGE_CATALOG"):
            raise HTTPException(404)
        with closing(store.connect()) as db:
            row = db.execute("SELECT secret,data FROM desk_binding WHERE id=?", (identifier,)).fetchone()
        binding = json.loads(row[1]) if row else {}
        token = webhook_token(request, binding.get("webhook_auth", "bearer"))
        if not row or not token or not compare_digest(row[0], digest(token)):
            raise HTTPException(401, "告警接入认证失败。")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 256_000:
                raise HTTPException(413, "告警体过大。")
        try:
            body = json.loads(raw)
            if not isinstance(body, (dict, list)) or (isinstance(body, list) and delivery_for(binding) != "mapping"):
                raise ValueError()
        except ValueError as error:
            raise HTTPException(422, "无效的监控告警 JSON。") from error
        return desk.receive(binding, body)

    @router.get("/incidents")
    def incidents(request: Request):
        guard(request)
        return desk.rows("desk_incident")

    @router.post("/investigation/coverage")
    def check_coverage(item: CoverageRequest, request: Request):
        guard(request)
        job, binding, service = desk.resolve_target(item)
        strategy = desk.settings.strategy(item.strategy_id, service)
        window, offset = desk.investigation_window(item.window, strategy)
        try:
            anchor = requested_time(item.at)
            labels = metric_filters(job, binding.get("metric_labels", []))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if not COVERAGE_WORKERS.acquire(blocking=False):
            raise HTTPException(429, "正在读取其他服务的监控，请稍后重试。")
        try:
            books = desk.settings.search(item.question, strategy, service) if item.question.strip() else []
            domains = list(dict.fromkeys(book["domain"] for book in books))
            metric = binding.get("metric_signal", "up")
            if metric not in METRIC_SIGNALS:
                raise HTTPException(422, "此接入的监控指标配置无效。")
            return coverage(binding, service, job, labels, store.path.parent, window, offset, anchor, domains, metric)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        finally:
            COVERAGE_WORKERS.release()

    @router.post("/incidents")
    def investigate(item: Investigation, request: Request):
        guard(request)
        job, binding, service = desk.resolve_target(item)
        if not item.question.strip():
            raise HTTPException(422, "填写调查问题。")
        try:
            anchor = requested_time(item.at)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        issue, _ = desk.new_incident(job, item.question.strip(), item.question.strip()[:180],
                                     binding_id=binding.get("id"), window=item.window, started=anchor, service=service,
                                     strategy_id=item.strategy_id)
        desk.start(issue["id"], model=item.model, allowed=("queued",))
        return desk.get("desk_incident", issue["id"])

    @router.get("/incidents/{identifier}")
    def incident(identifier: str, request: Request):
        guard(request)
        data = desk.get("desk_incident", identifier)
        events = store.team_flow_events(data["flow_ids"])
        investigation = store.get_run(data["result_id"]) if data.get("result_id") else None
        verification = store.get_run(data["verification_id"]) if data.get("verification_id") else None
        saved = store.get_inquiry(data["checkpoint"]) if data.get("checkpoint") and not investigation else None
        draft = saved["state"] if saved else None
        samples = data.get("verification_samples") or {}
        progress = None
        if investigation and data.get("resume_work") == "verify" and data.get("verification_anchor"):
            progress = {"anchor": data["verification_anchor"], "window_seconds": investigation["window_seconds"],
                        "total": len({rule[key] for rule in investigation["ops_recovery"] for key in ("probe", "sample_probe")}),
                        "samples": list(samples.values())}

        def report(run, fields):
            return {key: run[key] for key in fields if key in run} if run else None

        return {**data, "events": events,
                "scope": "desk/" + data["service"]["id"] if data.get("service") else None,
                "verify_available_at": verify_available(data, investigation), "verification_progress": progress,
                "draft_evidence": draft["evidence"] if draft else None,
                "draft_hypotheses": hypotheses(draft) if draft and draft["evidence"] else [],
                "can_retry_verification": bool(data["state"] == "complete" and verification and any(
                    row.get("current") is None for row in samples.values())),
                "investigation": report(investigation, ("evidence", "citations", "hypotheses", "recommendations", "operator_plan", "runbooks",
                                                        "conclusion", "unverified", "anchor", "window_seconds", "baseline_offset_seconds")),
                "verification": report(verification, ("evidence", "recovery_status", "anchor", "duration_ms"))}

    @router.post("/incidents/{identifier}/actions")
    def action(identifier: str, item: Action, request: Request):
        guard(request)
        data = desk.get("desk_incident", identifier)
        state = data["state"]
        active = ("running", "verifying")

        def start(**kwargs):
            try:
                if not desk.start(identifier, **kwargs):
                    raise HTTPException(429, "调查并发已满，稍后可继续。")
            except ValueError as error:
                raise HTTPException(409, str(error)) from error

        if item.action == "pause":
            desk.update("desk_incident", identifier, {"state": "pausing"}, active)
        elif item.action == "takeover":
            desk.update("desk_incident", identifier, {"state": "pausing", "handoff": True}
                        if state in (*active, "pausing") else {"state": "human"},
                        (state,) if state in (*active, "pausing", "paused", "failed", "queued", "complete") else ())
        elif item.action == "resume":
            if data.get("intake", {}).get("match") == "unassigned":
                raise HTTPException(422, "此告警未匹配已登记服务，请从服务目录发起调查。")
            if data.get("resume_work") == "verify":
                start(allowed=("paused", "failed", "human"), verify="resume")
            elif state in ("human", "failed") and data.get("result_id") and not data.get("checkpoint"):
                desk.update("desk_incident", identifier, {"state": "complete", "message": ""}, (state,))
            else:
                start(allowed=("paused", "failed", "queued", "human"))
        elif item.action == "note":
            try:
                changed = requested_time(item.changed_at)
            except ValueError as error:
                raise HTTPException(422, "处置时间需含时区且不能晚于当前。") from error
            if not item.note.strip():
                raise HTTPException(422, "填写处置或现场补充。")
            def save_note(current):
                update = {"notes": [*current["notes"], {"at": time(), "text": item.note.strip(),
                                                       "changed_at": changed}], "updated": time()}
                if changed is not None and changed != current.get("changed_at"):
                    if current["state"] not in (*FINISHED, "paused"):
                        raise HTTPException(409, "暂停当前步骤后再记录处置完成时间。")
                    update.update(RESET_VERIFY, changed_at=changed)
                return update

            desk.update("desk_incident", identifier, save_note, (*active, *FINISHED, "pausing", "paused", "queued"))
        elif item.action in ("verify", "retry_verification"):
            if data.get("resume_work"):
                raise HTTPException(409, "已有待继续的复测，请使用「继续复测」。")
            start(allowed=FINISHED if item.action == "verify" else ("complete",),
                  verify="new" if item.action == "verify" else "retry")
        elif item.action == "retry_probe":
            if not item.evidence_id or data.get("resume_work"):
                raise HTTPException(409, "请选择本轮未取得读数的证据。")
            start(allowed=(*FINISHED, "paused"), evidence_id=item.evidence_id)
        elif item.action == "close":
            try:
                _, host, _, _, scope = desk.query_setup(data)
                if not scope or data.get("recovery_status") != "recovered" or data.get("resume_work"):
                    raise ValueError("复测未确认所有必验项恢复。")
                prior = store.get_run(data.get("result_id"))
                report = store.get_run(data.get("verification_id"))
                if not prior or not report or report.get("prometheus_url") != host.url():
                    raise ValueError("监控地址已变化或缺少原始复测记录，请重新调查及复测。")
                confirm_recovery(scope, prior, report, data.get("changed_at"), measurements,
                                 saved_samples=data.get("verification_samples"))
            except ValueError as error:
                raise HTTPException(409, str(error)) from error

            def close(current):
                if any(current.get(key) != data.get(key) for key in ("result_id", "verification_id", "changed_at")):
                    raise HTTPException(409, "复测证据已变化，请刷新后再关单。")
                return {"state": "closed", "updated": time()}

            desk.update("desk_incident", identifier, close, ("complete",))
        else:
            raise HTTPException(422, "未知操作。")
        return desk.get("desk_incident", identifier)

    return router
