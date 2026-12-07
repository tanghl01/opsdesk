"""Shared model and evidence sessions for both terminal interfaces."""

import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from time import time

import httpx
from langchain_openai import ChatOpenAI
from openai import APIConnectionError

from .agent import configured_model
from .cases import Case
from .conversation import ask
from .flow_progress import observe_flow
from .inference_monitor import MODEL_URL
from .local_model import MODEL_NAME, local_model
from .memory import IncidentStore
from .ops_sources import inventory as ops_inventory
from .ops_workflow import investigate_ops, verify_ops
from .prometheus import DEFAULT_URL, LivePrometheus
from .recovery_check import VERIFY_COMMAND, VERIFY_INTENT, verify_recovery
from .service import load_snapshot, open_store

FOLLOW_UP = re.compile(r"继续|往下|刚才|同一|下钻|对应.*时段|哪[个台].*实例|哪个实例|哪台|再查|follow.?up|same window", re.I)
REFRESH = re.compile(r"最新|重新采样|刷新数据|此刻|latest|refresh", re.I)
INFERENCE = re.compile(r"首字|出字|推理|引擎排队|prefill|ttft|vllm|kv.?cache", re.I)
GENERAL = re.compile(r"dns|tls|证书|kubernetes|k8s|redis|kafka|rabbitmq|postgres|mysql|systemd|oom|数据库|磁盘|重传|丢包|内存|5xx|\b50[234]\b|发布|灰度|抓取|cpu|站点|接口", re.I)


def requested_time(value: str | None) -> float | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.timestamp() > time():
        raise ValueError("--at 需要带时区且不晚于当前的时间，例如 2026-12-05T14:51:55+08:00。")
    return parsed.timestamp()


def monitored_model():
    try:
        with httpx.Client(timeout=1, trust_env=False) as client:
            info = client.get(MODEL_URL + "/health").raise_for_status().json()
        if info.get("service") == "triage-inference-monitor":
            return ChatOpenAI(model=info["model"], api_key="local-loopback", base_url=MODEL_URL + "/v1",
                              temperature=0, max_tokens=460, timeout=100, max_retries=0)
    except (httpx.HTTPError, ValueError, KeyError):
        return None
    return None


class InferenceModel:
    """Start the existing local model only when an inference workflow needs it."""

    def __init__(self, factory=None):
        self.factory = factory
        self.client = None
        self.model_name = MODEL_NAME if factory else "规则取证"

    def bind_tools(self, *args, **kwargs):
        if self.client is None and self.factory:
            try:
                self.client = self.factory()
            except (OSError, ValueError):
                self.factory = None
        return self.client.bind_tools(*args, **kwargs) if self.client is not None else self

    def invoke(self, _):
        raise APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1"))


@dataclass
class TerminalSession:
    model: ChatOpenAI
    sources: dict[str, Case]
    store: IncidentStore
    live: LivePrometheus | None
    label: str
    anchor: float | None = None
    verify_run: str | None = None
    changed_at: float | None = None
    resume_run: str | None = None
    workflow: str = "auto"
    ops_model: ChatOpenAI | None = None
    no_model: bool = False
    resume_kind: str | None = None

    def engine_label(self, question=None):
        if self.ops_model:
            return f"模型 {self.ops_model.model_name}"
        if self.live is None or self.workflow == "inference" or (question and self.choose_workflow(question) == "inference"):
            return f"推理专项 · {self.model.model_name}"
        if self.workflow == "ops" or self.no_model:
            return "通用运维 · 知识库与规则取证"
        return "通用运维 / 推理专项 · 自动分流"

    def inventory(self):
        if self.live:
            known = {item["id"]: item["type"] for item in self.live.inventory()}
            if self.workflow != "inference":
                known.update((job, known.get(job, "Prometheus · 通用")) for job in ops_inventory(self.live))
            return sorted(known.items())
        return [(key, case.name) for key, case in self.sources.items()]

    def choose_workflow(self, question):
        if self.resume_kind:
            return self.resume_kind
        if self.workflow != "auto":
            return self.workflow
        if self.no_model:
            return "ops"
        if INFERENCE.search(question):
            return "inference"
        if GENERAL.search(question):
            return "ops"
        return "inference" if self.live.jobs and all(kind in ("local", "vllm") for kind in self.live.jobs.values()) else "ops"

    def run(self, question, on_step, previous):
        command = VERIFY_COMMAND.fullmatch(question.strip())
        verifying = bool(self.verify_run or command or (self.live and VERIFY_INTENT.search(question)))
        if verifying:
            if self.live is None:
                raise ValueError("请在 Prometheus 实时调查会话中复测恢复。")
            run_id = self.verify_run or (command.group(1) if command else None)
            if not run_id and previous:
                run_id = previous.get("recovery_of") or previous.get("id")
            prior = self.store.get_run(run_id) if run_id else None
            if not prior:
                raise ValueError("请先请模型给出排查与恢复计划，或用 /verify 加上原调查运行编号。")
        if self.live is None:
            return ask(self.model, question, self.sources, self.store, on_step, previous)
        workflow = prior.get("workflow", "inference") if verifying else self.choose_workflow(question)
        earlier_anchor = previous.get("anchor") if previous else None
        follow = earlier_anchor is not None and FOLLOW_UP.search(question) and not REFRESH.search(question)
        if not verifying and self.workflow == "auto" and not self.resume_kind and follow and previous.get("workflow") == "ops":
            workflow = "ops"
        self.live.anchor = self.anchor if self.anchor is not None else earlier_anchor if follow and not verifying else time()
        if not verifying and workflow == "inference" and not self.live.jobs and not self.resume_run:
            try:
                self.live.refresh_jobs()
            except ValueError:
                pass
            if not self.live.jobs:
                workflow = "ops"
                on_step({"role": "流程", "operation": "use_ops", "detail": "推理专项来源不可用，转入通用运维流程。"})
        jobs = self.live.jobs if workflow == "inference" else ({self.live.job: "ops"} if self.live.job else {})
        monitor = self.anchor is None and not self.resume_run
        if monitor and verifying:
            monitor = self.store.is_monitored_run(run_id)
        elif monitor and follow:
            monitor = bool(previous.get("live_monitor"))
        with observe_flow(self.store, jobs, "复测" if verifying else "调查", on_step, monitor=monitor) as (step, flow):
            if verifying:
                if workflow == "ops":
                    result = verify_ops(question, self.live, prior, self.changed_at, self.store, step)
                else:
                    result = verify_recovery(self.model, question, prior, self.live, self.live.anchor, self.changed_at, self.store, step)
            elif workflow == "ops":
                result = investigate_ops(self.ops_model, question, self.live, self.store, step, self.resume_run, previous,
                                         commit_evidence=step)
            else:
                options = {"resume_run": self.resume_run} if self.resume_run else {}
                result = ask(self.model, question, self.sources, self.store, step, previous, live=self.live, **options)
            flow["result"] = result["id"] or None
            result["flow_id"] = flow["id"]
            result["live_monitor"] = monitor
            if result.get("conclusion"):
                step({"role": "结论", "operation": "report", "detail": result["conclusion"], "run_id": result["id"],
                      "recovery_status": result.get("recovery_status"), "recommendations": result.get("recommendations", [])})
            return result


@contextmanager
def terminal_session(args):
    if getattr(args, "server", None):
        from .pilot_session import RemoteTerminal

        if args.snapshot or args.job or args.prometheus or args.workflow == "inference":
            raise ValueError("团队模式使用服务目录，请通过 --service 选择调查范围。")
        remote = RemoteTerminal(args)
        try:
            if args.resume_run:
                args.question = "继续原调查"
            yield remote
        finally:
            remote.client.close()
        return
    if getattr(args, "service", None):
        raise ValueError("--service 需与 --server 一起使用。")
    if args.snapshot and args.prometheus:
        raise ValueError("请为这一会话选择 Prometheus 或快照文件。")
    if len(args.snapshot) > 4:
        raise ValueError("一次最多加载四份快照。")
    anchor = requested_time(args.at)
    verify_run = getattr(args, "verify_run", None)
    resume_run = getattr(args, "resume_run", None)
    changed_at = requested_time(getattr(args, "changed_at", None))
    workflow = getattr(args, "workflow", "auto")
    no_model = getattr(args, "no_model", False)
    if no_model and args.remote:
        raise ValueError("--remote 和 --no-model 请选其一。")
    if (verify_run or changed_at is not None) and args.snapshot:
        raise ValueError("恢复复测需要使用 Prometheus。")
    if changed_at is not None and not (verify_run or VERIFY_COMMAND.fullmatch(args.question or "")):
        raise ValueError("请在 /verify 或 --verify-run 时使用 --changed-at。")
    if anchor is not None and args.snapshot:
        raise ValueError("--at 只用于 Prometheus 历史窗口。")
    store = open_store()
    context = None
    if resume_run:
        if args.question or args.snapshot or args.prometheus or args.job or anchor is not None or verify_run or changed_at is not None:
            raise ValueError("继续调查使用原问题、来源和时间窗，请单独指定 --resume-run。")
        saved = store.get_inquiry(resume_run)
        if saved is None:
            raise ValueError("没有找到可继续的调查。已完成的调查可用 show 查看。")
        context = saved["context"]
        anchor = context["anchor"]
        args.question = context["question"]
    with ExitStack() as stack:
        live = None
        resume_kind = context.get("workflow", "inference") if context else None
        if args.snapshot:
            sources = {f"snap{i}": load_snapshot(path) for i, path in enumerate(args.snapshot, 1)}
            label = "导入快照"
        else:
            sources = {}
            address = context["url"] if context else args.prometheus or os.getenv("TRIAGE_PROMETHEUS_URL", DEFAULT_URL)
            window = f"{context['window']}s" if context else args.window
            offset = f"{context['offset']}s" if context else args.baseline_offset
            job = context["job"] if context else args.job
            prior_id = verify_run or ((match := VERIFY_COMMAND.fullmatch(args.question or "")) and match.group(1))
            verify_context = store.get_run(prior_id) if prior_id and not args.prometheus else None
            if verify_context:
                address = verify_context.get("prometheus_url", address)
            skip_inventory = (resume_kind == "ops" or workflow == "ops" or (no_model and workflow == "auto")
                              or (verify_context or {}).get("workflow") == "ops")
            live = LivePrometheus(address, window, offset, job, anchor, include_lab=False,
                                  allow_empty=True, allow_unavailable=True, discover=not skip_inventory)
            stack.callback(live.close)
            if resume_kind == "inference":
                live.jobs = {source: live.jobs.get(source, "unknown") for source in context["sources"]}
            label = f"Prometheus {'历史回看' if anchor is not None else '实测'} · {window} 窗口"
        remote = configured_model() if args.remote else None
        if args.snapshot and args.remote and remote is None:
            raise ValueError("快照的远程模型模式需配置 TRIAGE_MODEL 和 TRIAGE_API_KEY。")

        def local():
            return monitored_model() or stack.enter_context(local_model())

        model = remote or InferenceModel(local if not no_model and not args.remote and workflow != "ops" else None)
        yield TerminalSession(model, sources, store, live, label, anchor, verify_run, changed_at, resume_run,
                              workflow, remote, no_model, resume_kind)
