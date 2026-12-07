"""Expose the read-only investigation workflow to the stock OpenCode terminal."""

import json
import os
import re
from argparse import Namespace
from hmac import compare_digest
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from time import time
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .flow_progress import dashboard_url
from .instances import number
from .recovery_check import VERIFY_COMMAND
from .service import open_store
from .session import terminal_session

MODEL = "investigation"
RUN = re.compile(r"^运行编号 `([a-f0-9]{32})`$", re.M)
SOURCE = re.compile(r"^当前服务 `([^`\n]+)`$", re.M)
SHORTCUTS = {"复测": "/verify", "复测恢复": "/verify", "查看监控": "/monitor", "查看来源": "/sources",
             "查看证据": "/evidence", "帮助": "/guide", "怎么用": "/guide"}
WORKERS = BoundedSemaphore(2)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class Message(BaseModel):
    role: str
    content: str | list[dict] | None = None

    def text(self):
        if isinstance(self.content, str):
            return self.content
        return "\n".join(part["text"] for part in self.content or []
                         if part.get("type") == "text" and isinstance(part.get("text"), str))


class Completion(BaseModel):
    model: str
    messages: list[Message] = Field(min_length=1, max_length=300)
    stream: bool = True


def authorize(authorization):
    token = os.environ.get("TRIAGE_OPENCODE_TOKEN", "")
    if not token or not compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "无效的本机值班台凭据")


@app.get("/health")
def health(authorization: str | None = Header(default=None)):
    authorize(authorization)
    return {"service": "triage-opencode"}


def run_question(question, messages, emit):
    question = SHORTCUTS.get(question, question)
    key, _, argument = question.partition(" ")
    if key in ("选服务", "切换服务"):
        key = "/use"
    if key == "/monitor":
        return f"[Grafana 实时监控]({dashboard_url()})"
    if key == "/guide":
        return ("## OpsDesk\n\n直接输入故障现象即可调查。\n\n"
                "- **查看来源** · 列出可用的 Prometheus 目标。\n"
                "- **选服务 <名称>** · 锁定当前会话的调查目标。\n"
                "- **复测** · 处理后沿用原调查基线核对恢复。\n"
                "- **查看证据** · 展开最近一次调查的查询和证据。\n"
                "- **查看监控** · 打开 Grafana 链接。")
    if key == "/verify" and not VERIFY_COMMAND.fullmatch(question):
        raise ValueError("用法为 /verify 或 /verify <原调查编号>。")

    prior = None
    source = None
    for message in reversed(messages):
        if message.role != "assistant":
            continue
        content = message.text()
        run_match = RUN.search(content)
        source_match = SOURCE.search(content)
        if run_match or source_match:
            if run_match:
                prior = open_store().get_run(run_match.group(1))
            if source_match:
                source = source_match.group(1)
            break
    if key == "/use" and argument.strip().lower() == "auto":
        return "当前服务 `auto`\n\n已恢复自动发现。"
    if key == "/evidence":
        if not prior:
            return "当前调查会话没有可展开的证据。先输入一个故障问题。"
        rows = prior.get("evidence", [])
        if not rows:
            return "这次运行没有记录到查询证据。"
        lines = ["## 查询证据"]
        for row in rows:
            lines += ["", f"**{row['title']}** [{row['id']}]", row["detail"]]
            queries = dict.fromkeys(row.get("queries", {}).values())
            for query in queries:
                if query:
                    lines += ["", "```", query, "```"]
        return "\n".join(lines)
    verify = VERIFY_COMMAND.fullmatch(question)
    verify_id = verify.group(1) if verify else None
    if verify and not verify_id:
        if prior:
            verify_id = prior.get("recovery_of") or prior["id"]
        else:
            raise ValueError("请先完成一次调查，或输入 /verify <原调查编号>。")
    if len(question) > 600:
        raise ValueError("调查问题最多 600 字。")
    selected = None if source in (None, "auto") else source
    args = Namespace(snapshot=[], prometheus=None, job=None if key in ("/sources", "/use") or verify else selected,
                     at=None, changed_at=None, window="5m",
                     baseline_offset=None, workflow="ops", remote=False, no_model=True, resume_run=None,
                     verify_run=verify_id, question=question)
    with terminal_session(args) as session:
        if key in ("/sources", "/use"):
            sources = session.inventory()
            if key == "/use" and argument.strip():
                requested = argument.strip()
                if requested in {name for name, _ in sources}:
                    return f"当前服务 `{requested}`\n\n直接输入故障现象，后续调查会沿用这个目标。"
                raise ValueError("找不到这个服务。先输入「查看来源」，再使用列表中的名称。")
            if not sources:
                return "当前没有可用的 Prometheus 来源。先确认 Prometheus 已启动并配置了采集目标。"
            try:
                rows = session.live.query('max by(job) (up{triage_environment!="lab"})')
                health = {row["metric"]["job"]: number(row["value"][1]) for row in rows}
            except (ValueError, KeyError, IndexError):
                health = {}
            lines = ["## 当前监控来源", ""]
            for name, label in sources:
                state = {0: "抓取失败", 1: "抓取正常"}.get(health.get(name), "状态待核实")
                lines.append(f"- **{name}** · {label} · {state}")
            if selected:
                lines += ["", f"当前锁定 **{selected}**。"]
            lines += ["", "输入「选服务 <名称>」锁定目标，或输入 `/use auto` 恢复自动发现。"]
            return "\n".join(lines)

        def on_step(event):
            if event["operation"] in ("phase", "select_ops_probes", "inquiry_started", "inquiry_resumed"):
                emit(f"- **{event['role']}** · {event['detail']}\n")
            for item in event.get("records", []):
                if item.get("current") is not None or item.get("kind") == "instance_recovery":
                    emit(f"- **{item['title']}** · {item['detail']} [{item['id']}]\n")

        result = session.run(question, on_step, prior)
    lines = ["\n## " + ("复测结论" if result.get("recovery_of") else "调查结论"), "", result["conclusion"]]
    if result.get("recommendations"):
        lines.extend(["", "### 下一步", *(f"- {line}" for line in result["recommendations"])])
    if result.get("id"):
        lines.extend(["", f"运行编号 `{result['id']}`"])
        if selected:
            lines.append(f"当前服务 `{selected}`")
        lines.append("输入「查看证据」展开查询，处理后输入「复测」。")
    return "\n".join(lines)


def result_chunks(request):
    messages = request.messages
    question = next((message.text().strip() for message in reversed(messages) if message.role == "user"), "")
    if request.model == "metadata":
        yield question.splitlines()[0][:30] if question else "OpsDesk"
        return
    if request.model != MODEL or not question:
        yield "请输入要调查的故障现象。"
        return
    queue = Queue()

    def run():
        if not WORKERS.acquire(blocking=False):
            queue.put("当前调查已达到并发上限，请稍后重试。")
            queue.put(None)
            return
        try:
            queue.put(run_question(question, messages, queue.put))
        except ValueError as error:
            queue.put(f"**待处理** · {error}")
        except Exception:
            import logging
            logging.getLogger(__name__).exception("OpenCode bridge investigation failed")
            queue.put("**调查中断。** 已完成的取证仍可通过值班台记录查看。")
        finally:
            WORKERS.release()
            queue.put(None)

    Thread(target=run, daemon=True, name="triage-opencode").start()
    while True:
        try:
            content = queue.get(timeout=3)
        except Empty:
            yield ""
            continue
        if content is None:
            break
        yield content


@app.post("/v1/chat/completions")
def complete(request: Completion, authorization: str | None = Header(default=None)):
    authorize(authorization)
    meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time()), "model": request.model}
    if not request.stream:
        return {**meta, "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": "".join(result_chunks(request))}}]}

    def stream():
        def chunk(delta, reason=None):
            data = {**meta, "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"

        yield chunk({"role": "assistant"})
        for content in result_chunks(request):
            yield chunk({"content": content}) if content else ": awaiting evidence\n\n"
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
