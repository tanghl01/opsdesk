"""Textual workbench for investigations and clickable evidence."""

import json
from datetime import datetime
from time import monotonic

from openai import APIError
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Footer, Input, RichLog, Static, TabbedContent, TabPane

from .instances import evidence_lines
from .flow_progress import calls_read_tool, dashboard_url
from .queue_pressure import LABELS
from .session import TerminalSession


class TriageConsole(App):
    TITLE = "推理值班台"
    BINDINGS = [
        Binding("ctrl+l", "focus_question", "输入", priority=True),
        Binding("ctrl+b", "toggle_inspector", "证据栏", priority=True),
        Binding("ctrl+t", "inspect('calls')", "步骤", priority=True),
        Binding("ctrl+g", "inspect('metrics-tab')", "指标", priority=True),
        Binding("ctrl+e", "inspect('facts')", "查询", priority=True),
        Binding("ctrl+q", "quit", "退出"),
    ]
    CSS = """
    Screen { background: $background; color: $text; }
    #mast { height: 2; padding: 0 2; align-vertical: middle; }
    #title { width: auto; color: $text; text-style: bold; }
    #context { width: 1fr; color: $text-muted; content-align: right middle; text-overflow: ellipsis; }
    #sources, #state { height: 1; padding: 0 2; text-overflow: ellipsis; }
    #sources { color: $text-muted; }
    #state { color: $primary; background: $surface; }
    #workspace { height: 1fr; padding: 1 2 0 2; }
    #left { width: 1fr; min-width: 0; }
    #right { width: 38; margin-left: 2; background: $surface; }
    .caption { height: 1; padding: 0 1; color: $text-muted; }
    #answer { background: $background; height: 1fr; padding-right: 1; }
    #details { height: 1fr; border: none; }
    #trace, #instances, #evidence { padding: 0 1; }
    #trace, #instances, #evidence, #metrics { height: 1fr; background: $surface; }
    RichLog, DataTable { scrollbar-size: 1 1; }
    TabPane { height: 1fr; padding: 0; }
    #composer { height: 3; margin: 1 2 0 2; align-vertical: middle; background: $surface; border-left: heavy $primary; }
    #question { width: 1fr; border: none; background: $surface; padding: 1; }
    #question:focus { border: none; background: $surface; }
    #send, #verify { min-width: 8; width: auto; height: 1; margin-right: 1; }
    Footer { background: $background; color: $text-muted; }
    .hide-inspector #right { display: none; }
    .compact #mast, .compact #sources, .compact #state { padding-left: 1; padding-right: 1; }
    .compact #context { display: none; }
    .compact #workspace { padding: 1 1 0 1; }
    .compact #right { display: none; width: 1fr; margin: 0; }
    .compact.show-inspector #right { display: block; }
    .compact.show-inspector #left { display: none; }
    .compact #composer { margin-left: 1; margin-right: 1; }
    """

    def __init__(self, session: TerminalSession):
        super().__init__()
        self.theme = "tokyo-night"
        self.session = session
        self.previous = None
        self.pending = False
        self.rows: dict[str, dict] = {}
        self.call_count = 0
        self.started = None
        self.stage = "待命"
        self.metric_targets: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Horizontal(id="mast"):
            yield Static("推理值班台", id="title")
            yield Static(Text(f"{self.session.label}  ·  {self.session.engine_label()}"), id="context")
        yield Static(id="sources")
        with Horizontal(id="workspace"):
            with Vertical(id="left"):
                yield RichLog(id="answer", wrap=True, markup=False)
            with Vertical(id="right"):
                yield Static("取证详情", classes="caption")
                with TabbedContent(id="details", initial="calls"):
                    with TabPane("步骤", id="calls"):
                        yield RichLog(id="trace", wrap=True, markup=False)
                    with TabPane("指标", id="metrics-tab"):
                        yield DataTable(id="metrics", cursor_type="row")
                    with TabPane("实例", id="drilldown"):
                        yield RichLog(id="instances", wrap=True, markup=False)
                    with TabPane("查询", id="facts"):
                        yield RichLog(id="evidence", wrap=True, markup=False)
        with Horizontal(id="composer"):
            yield Input(placeholder="描述故障现象或调查目标", max_length=600, id="question")
            yield Button("调查", id="send", variant="primary", compact=True)
            yield Button("复测", id="verify", disabled=True, compact=True)
        yield Static("待命", id="state")
        yield Footer()

    def on_mount(self):
        self.query_one("#metrics", DataTable).add_columns("指标", "基线", "故障窗", "当前", "变化", "验收")
        self.refresh_sources()
        self.query_one("#answer", RichLog).write(Text("输入故障现象开始调查   ·   Ctrl+P 打开命令菜单", style="dim"))
        self.action_focus_question()
        self.set_interval(1, self.tick)

    @work(thread=True, exclusive=True, group="source-inventory")
    def refresh_sources(self):
        sources = [name for name, _ in self.session.inventory()]
        names = "、".join(sources[:3]) + (f" 等 {len(sources)} 个" if len(sources) > 3 else "")
        self.call_from_thread(self.show_sources, names)

    def show_sources(self, names):
        selected = getattr(self.session, "service", None)
        service = f"当前服务  {selected}    ·    " if isinstance(selected, str) else ""
        self.query_one("#sources", Static).update(Text(service + (f"监控来源  {names}" if names else "暂无可调查的监控来源")))

    def on_resize(self, event):
        self.screen.set_class(event.size.width < 96, "compact")

    def action_focus_question(self):
        self.screen.remove_class("show-inspector")
        self.query_one("#question", Input).focus()

    def action_inspect(self, tab):
        self.screen.remove_class("hide-inspector")
        self.screen.add_class("show-inspector")
        self.query_one("#details", TabbedContent).active = tab

    def action_toggle_inspector(self):
        if self.screen.has_class("compact"):
            self.screen.toggle_class("show-inspector")
        else:
            self.screen.toggle_class("hide-inspector")

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("可用服务", "列出当前有权访问的数据来源", self.list_sources)
        yield SystemCommand("执行步骤", "打开查询和推理轨迹", lambda: self.action_inspect("calls"))
        yield SystemCommand("指标核对", "查看基线、故障窗和当前指标", lambda: self.action_inspect("metrics-tab"))
        yield SystemCommand("查看证据查询", "打开 PromQL 与来源详情", lambda: self.action_inspect("facts"))
        yield SystemCommand("网页监控地址", "显示 Grafana 原生仪表板链接", lambda: self.local_command("/monitor"))

    def color(self, semantic, bold=False):
        color = getattr(self.current_theme, semantic) or ""
        return f"bold {color}".strip() if bold else color

    @work(thread=True, exclusive=True, group="show-sources")
    def list_sources(self):
        entries = self.session.inventory()
        message = "\n".join(f"{label}  ·  {name}" for name, label in entries) or "暂无可访问的服务。"
        self.call_from_thread(self.notice, message)

    def notice(self, message):
        self.query_one("#answer", RichLog).write(Text(message, style="dim"))

    def local_command(self, question):
        command, _, value = question.partition(" ")
        if command in ("/", "/commands"):
            self.action_command_palette()
        elif command == "/help":
            self.notice("/sources  可用来源    /service <范围>  切换服务\n"
                        "/trace  工具步骤    /metrics  指标    /evidence  查询证据\n"
                        "/verify [调查编号]  复测    /monitor  同步监控地址")
        elif command == "/sources":
            self.list_sources()
        elif command in ("/trace", "/metrics", "/evidence"):
            self.action_inspect({"/trace": "calls", "/metrics": "metrics-tab", "/evidence": "facts"}[command])
        elif command == "/service":
            if not value.strip() or not hasattr(self.session, "select_service"):
                self.notice("团队模式使用 /sources 查看目录，再输入 /service <范围>。")
            elif self.pending:
                self.notice("当前调查结束后可切换服务。")
            else:
                self.session.select_service(value.strip())
                self.previous = None
                self.query_one("#verify", Button).disabled = True
                self.refresh_sources()
                self.notice(f"已选择服务  {value.strip()}，提交时由服务端确认范围和权限。")
        elif command == "/monitor":
            link = getattr(self.session, "monitor_url", dashboard_url())
            self.query_one("#answer", RichLog).write(Text(link, style=f"underline link {link}"))
        elif command not in ("/verify",) and command.startswith("/"):
            self.notice("命令未识别。输入 /help 查看可用命令。")
        else:
            return False
        return True

    @on(Input.Submitted)
    def entered(self, event: Input.Submitted):
        self.submit(event.value)

    @on(Button.Pressed, "#send")
    def clicked(self):
        self.submit(self.query_one("#question", Input).value)

    @on(Button.Pressed, "#verify")
    def verify_clicked(self):
        self.submit("/verify")

    def submit(self, question):
        question = question.strip()
        if self.local_command(question):
            self.query_one("#question", Input).value = ""
            return
        if not question or self.pending:
            return
        self.pending = True
        self.started = monotonic()
        self.rows.clear()
        self.metric_targets.clear()
        self.call_count = 0
        self.query_one("#metrics", DataTable).clear()
        self.query_one("#trace", RichLog).clear()
        self.query_one("#evidence", RichLog).clear()
        self.query_one("#instances", RichLog).clear()
        self.query_one("#details", TabbedContent).active = "calls"
        self.query_one("#answer", RichLog).write(Text("\n› " + question, style=self.color("primary", bold=True)))
        self.query_one("#question", Input).value = ""
        self.query_one("#send", Button).disabled = True
        self.query_one("#verify", Button).disabled = True
        self.status("正在规划…")
        self.investigate(question)

    def status(self, message):
        self.stage = message
        self.tick()

    def tick(self):
        state = next(iter(self.query("#state")), None)
        if not isinstance(state, Static):
            return
        elapsed = f"    {int(monotonic() - self.started)} 秒" if self.started is not None else ""
        calls = f"    取证 {self.call_count} 次" if self.started is not None or self.call_count else ""
        state.update(Text(f"{self.stage}{elapsed}{calls}"))

    @work(thread=True, exclusive=True)
    def investigate(self, question):
        try:
            result = self.session.run(question, lambda event: self.call_from_thread(self.consume, event), self.previous)
            self.call_from_thread(self.finished, result, None)
        except (APIError, ValueError, OSError) as error:
            message = str(error) if isinstance(error, ValueError) else f"查询中断（{type(error).__name__}）。"
            self.call_from_thread(self.finished, None, message)

    def consume(self, event):
        view = self.query_one("#trace", RichLog)
        if calls_read_tool(event):
            self.call_count += 1
        if event.get("phase"):
            self.status(event["phase"])
        if event["operation"] in ("scope", "probe_reason", "select_ops_probes", "model_unavailable", "model_call",
                                  "model_retry", "model_recovered", "ops_priorities_fallback", "inquiry_started", "inquiry_resumed"):
            self.notice(event["detail"])
        if event["role"] == "模型" and "args" in event:
            view.write(Text(event["operation"] + " " + json.dumps(event["args"], ensure_ascii=False), style=self.color("secondary")))
        else:
            elapsed = f" · {event['elapsed_ms']:.0f} ms" if event["operation"] == "model_call" else ""
            view.write(Text(event["role"] + " · " + event["detail"] + elapsed))
        update_metrics = False
        for item in event.get("records", []):
            key = event["scope"] + "/" + item["id"]
            self.rows[key] = item
            if item["kind"].startswith("instance_"):
                update_metrics |= item["kind"] in ("instance_pressure", "instance_recovery", "instance_ops_signal")
                heading = Text(f"\n{key}  {item['title']}", style=self.color("primary", bold=True))
                self.query_one("#instances", RichLog).write(heading)
                self.query_one("#instances", RichLog).write(Text("\n".join(evidence_lines(item))))
                if "queries" in item:
                    evidence = self.query_one("#evidence", RichLog)
                    evidence.write(heading)
                    evidence.write(Text("\n".join(evidence_lines(item, with_queries=True))))
            elif "current" in item:
                update_metrics = True
            else:
                self.query_one("#evidence", RichLog).write(Text(f"{key}  {item['title']}\n{item['detail']}"))
        if update_metrics:
            self.render_metrics()

    def render_metrics(self):
        table = self.query_one("#metrics", DataTable)
        table.clear()
        self.metric_targets.clear()

        def add(parent, name, baseline, current, incident=None, unit="", metric="", check=None):
            difference = None if baseline is None or current is None else current - baseline
            show = lambda value: "—" if value is None else f"{value:g}{unit}"
            row_key = f"{parent}/{metric}" if metric else parent
            self.metric_targets[row_key] = parent
            verdict = "" if check is None else {True: "达标", False: "超限", None: "待核实"}[check["passed"]]
            level = {"达标": "success", "超限": "error", "待核实": "warning"}.get(verdict)
            table.add_row(name, show(baseline), show(incident), show(current),
                          Text("—" if difference is None else f"{difference:+.3g}", style="dim"),
                          Text(verdict, style=self.color(level) if level else ""),
                          key=row_key)

        for key, item in self.rows.items():
            if item["kind"] == "instance_pressure":
                for metric, label in LABELS.items():
                    baseline, current = (item["windows"][window].get(metric) for window in ("baseline", "current"))
                    if baseline is not None or current is not None:
                        add(key, f"{item['instance']} · {label}", baseline, current, metric=metric)
            elif item["kind"] == "instance_recovery":
                for metric, values in item["checks"].items():
                    add(key, f"{item['instance']} · {LABELS[metric]}", values["baseline"], values["after"],
                        values["incident"], metric=metric, check=values)
            elif item["kind"] == "instance_ops_signal":
                add(key, f"{item['source']} · {item['title']}", item["baseline"], item["current"], item.get("incident"),
                    unit=" " + item["unit"] if item["unit"] else "", check=item if "passed" in item else None)
            elif "current" in item:
                add(key, item["title"], item["baseline"], item["current"], unit=" " + item["unit"])

    @on(DataTable.RowSelected, "#metrics")
    def inspect_evidence(self, event):
        key = event.row_key.value
        item = self.rows.get(self.metric_targets.get(key, key))
        if item:
            evidence = self.query_one("#evidence", RichLog)
            evidence.write(Text(f"\n{key}  {item['title']}\n{item.get('detail', '')}", style=self.color("secondary")))
            if item.get("query"):
                if "time" in item:
                    observed_at = datetime.fromtimestamp(item["time"]).strftime("%Y-%m-%d %H:%M:%S")
                    evidence.write(Text(f"评估时间 {observed_at} · 窗口 {item['window_seconds']} 秒 · 基线偏移 {item['baseline_offset_seconds']} 秒",
                                        style="dim"))
                evidence.write(Text(f"当前  {item['query']}\n基线  {item['baseline_query']}"))
            elif item.get("queries"):
                evidence.write(Text("\n".join(evidence_lines(item, with_queries=True))))
            self.action_inspect("facts")

    def finished(self, result, error):
        answer = self.query_one("#answer", RichLog)
        if error:
            answer.write(Text(error, style=self.color("error")))
        if result:
            self.previous = result
            if result["answer"]:
                answer.write(Text("模型  " + result["answer"]))
            level = {"not_recovered": "error", "insufficient": "warning", "recovered": "success"}.get(result.get("recovery_status"))
            answer.write(Text(result["conclusion"], style=self.color(level, bold=True) if level else ""))
            advice = result.get("recommendations", [])
            if advice:
                answer.write(Text("\n处置建议", style="bold"))
                for line in advice:
                    answer.write(Text("• " + line))
            if result.get("recovery_of"):
                self.query_one("#details", TabbedContent).active = "metrics-tab"
        self.pending = False
        self.started = None
        self.query_one("#send", Button).disabled = False
        last = self.previous or {}
        can_verify = ((last.get("operating_plan") or {}).get("mode") == "accepted"
                      or last.get("recovery_of") or last.get("workflow") == "ops")
        self.query_one("#verify", Button).disabled = not bool(can_verify)
        self.refresh_sources()
        self.status(("复测完成" if result.get("recovery_of") else "调查完成") if result else "查询失败")
        self.action_focus_question()
