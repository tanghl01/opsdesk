"""Run scoped investigations on the backend and stream them to the terminal."""

import json
import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from time import time
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from .agent import configured_model
from .flow_progress import observe_flow
from .model_meter import ModelMeter
from .ops_catalog import INSTANCE_PROBE_TARGETS, PROBES, metric_query
from .ops_hypotheses import verify_batch
from .cloudwatch import CloudWatchHistory
from .zabbix import ZabbixHistory
from .ops_sources import OPTIONAL, collect, instance_retry_windows
from .ops_workflow import MAX_ROUNDS, investigate_ops, verify_ops
from .pilot import Config, load_catalog
from .pilot_metrics import open_metric_routes
from .prometheus import LivePrometheus, duration_seconds
from .recovery_check import VERIFY_COMMAND
from .redaction import redact
from .session import requested_time
from .team_experience import recall_experience
from .team_knowledge import TeamKnowledge
from .team_metrics import PROBE_DURATION

RUN_ID = re.compile(r"^[a-f0-9]{32}$")
WORKERS = BoundedSemaphore(4)


class PilotRequest(Config):
    service: str | None = Field(default=None, max_length=200)
    question: str | None = Field(default=None, min_length=1, max_length=600)
    verify_run: str | None = Field(default=None, pattern=RUN_ID.pattern)
    resume_run: str | None = Field(default=None, pattern=RUN_ID.pattern)
    window: str = "5m"
    baseline_offset: str | None = None
    at: str | None = None
    changed_at: str | None = None
    model: bool = True


@dataclass(frozen=True)
class ScopedWindow:
    """Query coordinates when the default connection itself cannot be opened."""

    url: str
    window: int
    offset: int
    anchor: float
    job: str


def resolve_request(catalog, identity, payload, store, *, operator_required=True):
    if sum(value is not None for value in (payload.question, payload.verify_run, payload.resume_run)) != 1:
        raise ValueError("请提交调查问题、复测编号或续跑编号中的一项。")
    if payload.changed_at and not payload.verify_run:
        raise ValueError("只有复测需要处置完成时间。")
    if payload.resume_run or payload.verify_run:
        if payload.resume_run and payload.at:
            raise ValueError("续跑沿用原时间窗。")
        saved = store.get_inquiry(payload.resume_run) if payload.resume_run else store.get_run(payload.verify_run)
        context = saved.get("context", saved) if saved else {}
        if not context.get("pilot_scope"):
            raise PermissionError("调查不存在或当前身份无权访问。")
        scope = catalog.resolve(context["pilot_scope"], identity)
        if operator_required:
            scope.require_operator(identity)
        if scope.revision() != context["catalog_revision"]:
            raise ValueError("服务目录或验收策略已变更，请按新配置重新调查。")
        if payload.service and catalog.resolve(payload.service, identity).id != scope.id:
            raise ValueError("复测和续跑沿用原调查服务。")
        return scope, context
    if not payload.service:
        raise ValueError("请先选择要调查的服务。")
    scope = catalog.resolve(payload.service, identity)
    if operator_required:
        scope.require_operator(identity)
    return scope, {}


@contextmanager
def connected_metric_routes(scope, window, offset, anchor, **routing_options):
    """Share client settings between staged checks and authenticated investigations."""
    with ExitStack() as stack:
        def open_client(endpoint, headers):
            client = LivePrometheus(endpoint, window, offset, scope.id, anchor=anchor,
                                    use_environment=False, allow_empty=True, discover=False)
            stack.callback(client.close)
            client.http.headers.update(headers)
            return client

        def open_native(source, endpoint, headers):
            client = ZabbixHistory(endpoint, headers) if source.provider == "zabbix" else CloudWatchHistory(source)
            stack.callback(client.close)
            return client

        yield open_metric_routes(scope, open_client, open_native=open_native, **routing_options)


class MetricSourcesUnavailable(ValueError):
    """No configured source can start a scoped investigation."""


@contextmanager
def pilot_flow(identity, scope, store, display, *, kind, anchor, window, offset, monitor,
               authorize_event=None, register_flow=None, write_guard=None, expected_url=None, expected_routes=None,
               auxiliary_mode="current", on_evidence_write=None, connect_metrics=True):
    def authorized():
        catalog = load_catalog()
        if not catalog or not any(item.id == scope.id and item.revision() == scope.revision() and identity.can_access(item)
                                  for item in catalog.services):
            return False
        return authorize_event(catalog) if authorize_event else True

    if not authorized():
        raise PermissionError("目标服务权限已失效。")
    anchor = time() - scope.metric_lag_seconds() if anchor is None else anchor
    seconds = duration_seconds(window)
    baseline = duration_seconds(offset) if offset else seconds
    if baseline < seconds:
        raise ValueError("基线偏移需至少一个窗口，以免两个窗口重叠。")
    with connected_metric_routes(scope, window, offset, anchor, expected_url=expected_url, expected_snapshot=expected_routes,
                                 auxiliary_mode=auxiliary_mode, connect_metrics=connect_metrics) as routes:
        default = routes.readers["default"]
        live = default.client
        if default.native or live is None:
            if kind not in ("接入检查", "复测") and not any(target.client for target in routes.readers.values()) and not routes.auxiliary:
                raise MetricSourcesUnavailable(default.error)
            live = ScopedWindow(default.address, seconds, baseline, anchor, scope.id)
        if not authorized():
            raise PermissionError("目标服务权限已失效。")
        with observe_flow(store, {scope.id: "ops"}, kind, display,
                          scope=scope.id, actor=identity.subject, monitor=monitor,
                          measure_render=register_flow is not None, guard=write_guard,
                          register=register_flow, on_evidence_write=on_evidence_write) as (step, flow):
            step({"role": "流程", "operation": "scope", "phase": "服务范围", "scope": scope.id,
                  "detail": f"{scope.name} · {scope.id} · 目录版本 {scope.revision()}"})
            if connect_metrics and default.client is None:
                step({"role": "值班台", "operation": "default_metrics_unavailable", "scope": scope.id,
                      "detail": "默认指标来源不可用。各分层指标和辅助来源按各自配置读取。"})

            def audit(key, outcome, baseline, current, seconds=0, *, baseline_outcome=None, current_outcome=None,
                      metric_target=None):
                auxiliary = OPTIONAL[key][0].lower() if key in OPTIONAL else None
                probe = INSTANCE_PROBE_TARGETS.get(key, key)
                reader = routes.readers[metric_target] if metric_target is not None else routes.for_probe(probe)
                datasource = auxiliary or (reader.native.provider if reader.native else "prometheus")
                store.audit_tool(identity.subject, flow["id"], scope.id, key, datasource, outcome, baseline, current,
                                 target_id=auxiliary or reader.name, window_seconds=live.window,
                                 baseline_outcome=baseline_outcome, current_outcome=current_outcome)
                PROBE_DURATION.labels(datasource, outcome).observe(seconds)

            yield live, step, flow, {"scope": scope, "authorize": authorized, "audit": audit, "metric_routes": routes}


def run_pilot(payload, identity, scope, prior, store, display, *, reader=None, watch_event=False,
              checkpoint_control=None, authorize_event=None, register_flow=None, write_guard=None, verification_run=None,
              sample_control=None, saved_samples=None, on_evidence_write=None, alert_title=None, continued_from=None,
              finish_guard=None):
    if payload.resume_run and prior.get("continued_from"):
        source_id = prior["continued_from"]
        if continued_from and continued_from["id"] != source_id:
            raise ValueError("保存的补查步骤与原调查不一致。")
        continued_from = continued_from or store.get_run(source_id)
        if not continued_from:
            raise ValueError("缺少补查所需的原始报告。")
    source = prior if payload.resume_run else continued_from or prior
    question = prior.get("question") if payload.resume_run else redact(payload.question or "/verify")
    anchor = source["anchor"] if payload.resume_run or continued_from else requested_time(payload.at)
    window = source.get("window", source.get("window_seconds"))
    offset = source.get("offset", source.get("baseline_offset_seconds"))
    monitor = watch_event or not (payload.at or payload.resume_run)
    auxiliary_mode = "recorded" if payload.resume_run or continued_from else "none" if payload.verify_run else "current"
    if monitor and payload.verify_run and not watch_event:
        monitor = store.is_monitored_run(prior["id"])
    with pilot_flow(identity, scope, store, display, kind="复测" if payload.verify_run else "调查",
                    anchor=anchor, window=f"{window}s" if window else payload.window,
                    offset=f"{offset}s" if offset else payload.baseline_offset, monitor=monitor,
                    authorize_event=authorize_event, register_flow=register_flow, write_guard=write_guard,
                    expected_routes=source.get("metric_routes"),
                    expected_url=source.get("url", source.get("prometheus_url")),
                    auxiliary_mode=auxiliary_mode, on_evidence_write=on_evidence_write) as (live, step, flow, options):
        if reader:
            options["reader"] = reader
        if payload.verify_run:
            result = verify_ops(question, live, prior, requested_time(payload.changed_at), store, step,
                                run_id=verification_run, write_guard=write_guard, sample_control=sample_control,
                                saved_samples=saved_samples, finish_guard=finish_guard, **options)
        else:
            knowledge = TeamKnowledge(store)

            def search(question):
                if not options["authorize"]():
                    raise PermissionError("目标服务权限已失效。")
                return knowledge.search(question, scope.id)

            def current_book(book):
                return not book.get("private") or options["authorize"]() and knowledge.current(book, scope.id)

            def model_book(book):
                if not book.get("private"):
                    return True
                catalog = load_catalog()
                return (options["authorize"]() and catalog and any(
                    item.id == scope.id and item.knowledge_model_context for item in catalog.services
                ))

            def experience(question):
                if not options["authorize"]():
                    raise PermissionError("目标服务权限已失效。")
                return recall_experience(store, scope, question)

            def model_experience(entries):
                catalog = load_catalog()
                return entries if (options["authorize"]() and catalog and any(
                    item.id == scope.id and item.experience_model_context for item in catalog.services
                )) else []

            policy = scope.alert_investigation
            limit = policy.max_model_calls if policy else 5
            model, model_setup_issue = None, None
            if payload.model:
                if not limit:
                    model_setup_issue = "budget"
                else:
                    try:
                        model = configured_model()
                    except (ValueError, TypeError, ImportError, httpx.InvalidURL):
                        model_setup_issue = "invalid_configuration"
                    else:
                        if model is None:
                            model_setup_issue = "not_configured"
            result = investigate_ops(model, question, live, store, step,
                                     payload.resume_run, checkpoint_control=checkpoint_control, search=search,
                                     continued_from=continued_from, max_rounds=3 if continued_from else MAX_ROUNDS,
                                     current_book=current_book, model_book=model_book, write_guard=write_guard,
                                     experience_search=experience, model_experience=model_experience,
                                     model_meter=ModelMeter(store, flow["id"], step, limit, guard=write_guard) if model else None,
                                     commit_evidence=step, alert_title=alert_title, model_setup_issue=model_setup_issue,
                                     finish_guard=finish_guard, **options)
        flow["result"] = result["id"]
        result["flow_id"] = flow["id"]
        step({"role": "结论", "operation": "report", "detail": result["conclusion"], "scope": scope.id,
              "run_id": result["id"], "recovery_status": result.get("recovery_status"),
              "recommendations": result["recommendations"]})
        return result


def retry_pilot_probe(identity, scope, store, display, *, original, window, offset, endpoint, authorize_event,
                      register_flow, write_guard, expected_routes=None, on_evidence_write=None):
    end = original["end"]
    key = original["probe"]
    target = scope.resolved_metric_probes().get(key, "default")
    binding = scope.metric_bindings()[target]
    if key in PROBES and metric_query(key, scope.id, window, labels=binding.labels,
                                     native=binding.native) != original["query"]:
        raise ValueError("原查询定义已变化，请使用新的调查窗口重新取证。")
    with pilot_flow(identity, scope, store, display, kind="单项重试", anchor=end,
                    window=f"{window}s", offset=f"{offset}s", monitor=True,
                    authorize_event=authorize_event, register_flow=register_flow, write_guard=write_guard, expected_url=endpoint,
                    expected_routes=expected_routes, on_evidence_write=on_evidence_write,
                    auxiliary_mode="recorded" if key in OPTIONAL else "none") as (live, step, _, options):
        step({"role": "流程", "operation": "retry_probe", "detail": original["title"],
              "scope": scope.id, "phase": "单项取证", "read_started": True,
              "query_ids": [original["id"]], "query_titles": [original["title"]]})
        requests = [{"id": original["id"], "job": scope.id, "probe": key}]
        instance_required = any(rule.probe == key and rule.per_instance for rule in scope.recovery)
        row, = collect(live, requests, original["baseline_end"], end,
                       read_baseline=key in PROBES and original["baseline"] is None,
                       read_current=original["current"] is None,
                       instance_windows=instance_retry_windows(original, required=instance_required), **options)
        verify_batch(requests, [row], end=end, window=window, baseline_end=original["baseline_end"],
                     metric_routes=options["metric_routes"])
        if row["query"] != original["query"]:
            raise ValueError("原查询定义已变化，请使用新的调查窗口重新取证。")
        step({"role": "取证员", "operation": "read_ops_probe_retry", "detail": row["detail"],
              "scope": scope.id, "records": [row]})
        return row


def pilot_stream(payload, identity, scope, prior, store):
    messages = Queue()

    def authorized(catalog):
        return any(item.id == scope.id and item.can_operate(identity) for item in catalog.services)

    def run():
        if not WORKERS.acquire(blocking=False):
            messages.put({"error": "当前调查达到并发上限，请稍后重试。"})
            return
        try:
            result = run_pilot(payload, identity, scope, prior, store, lambda event: messages.put({"event": event}),
                               authorize_event=authorized)
            messages.put({"result": result})
        except (PermissionError, ValueError) as error:
            messages.put({"error": str(error)})
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Scoped investigation failed")
            messages.put({"error": "后台调查中断。已保存的调查可通过运行编号续跑。"})
        finally:
            WORKERS.release()

    Thread(target=run, daemon=True, name="triage-pilot").start()
    while True:
        try:
            item = messages.get(timeout=4)
        except Empty:
            item = {"heartbeat": True}
        yield json.dumps(item, ensure_ascii=False) + "\n"
        if "error" in item or "result" in item:
            break


class RemoteTerminal:
    def __init__(self, args):
        address = urlsplit(args.server)
        if (address.scheme != "https" and not (address.scheme == "http" and address.hostname in ("127.0.0.1", "localhost", "::1"))
                or not address.hostname or address.username or address.password or address.query or address.fragment):
            raise ValueError("远程值班台请使用 HTTPS 地址。")
        token = os.environ.get("TRIAGE_ACCESS_TOKEN")
        if not token:
            raise ValueError("请通过 TRIAGE_ACCESS_TOKEN 提供公司 API 访问令牌。")
        self.client = httpx.Client(base_url=args.server.rstrip("/"), headers={"Authorization": f"Bearer {token}"},
                                   timeout=15, follow_redirects=False, trust_env=False)
        self.args = args
        self.service = args.service
        self.label = "团队值班台"
        self.monitor_url = args.server.rstrip("/") + "/monitor"

    def engine_label(self, question=None):
        return "规则取证" if self.args.no_model else "团队模型 · 规则降级"

    def inventory(self):
        try:
            reply = self.client.get("/api/pilot/services").raise_for_status()
            return [(item["id"], item["name"] + (" · 只读" if item.get("can_operate") is False else ""))
                    for item in reply.json()]
        except httpx.HTTPError:
            return []

    def select_service(self, service):
        self.service = service
        return service

    def run(self, question, on_step, previous):
        args = self.args
        verify = VERIFY_COMMAND.fullmatch(question.strip())
        verify_id = args.verify_run or (verify.group(1) if verify else None)
        if verify and not verify_id and previous:
            verify_id = previous.get("recovery_of") or previous["id"]
        if verify and not verify_id:
            raise ValueError("先完成一次调查，再用 /verify 复测，或给出原调查编号。")
        payload = PilotRequest(service=self.service, question=None if verify_id or args.resume_run else question,
                               verify_run=verify_id, resume_run=args.resume_run, at=args.at, changed_at=args.changed_at,
                               window=args.window, baseline_offset=args.baseline_offset, model=not args.no_model)
        try:
            with self.client.stream("POST", "/api/pilot/run", json=payload.model_dump(mode="json")) as reply:
                if reply.is_error:
                    reply.read()
                    detail = reply.json().get("detail")
                    raise ValueError(detail if isinstance(detail, str) else f"服务请求失败（{reply.status_code}）。")
                for line in reply.iter_lines():
                    if not line:
                        continue
                    message = json.loads(line)
                    if "event" in message:
                        on_step(message["event"])
                    if "error" in message:
                        raise ValueError(message["error"])
                    if "result" in message:
                        return message["result"]
        except httpx.HTTPError as error:
            raise ValueError("与团队值班台的连接中断，请按调查编号到监控页查看进度。") from error
        raise ValueError("团队值班台没有返回最终状态，请按调查编号查看进度。")
