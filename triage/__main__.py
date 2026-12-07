"""Terminal entry point for Inference Triage."""

import argparse
import json
import sys
from pathlib import Path

from openai import APIError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .cases import CASES
from .eval import replay
from .instances import evidence_lines
from .service import SNAPSHOT_QUESTION, diagnose_case, load_snapshot, open_store
from .session import terminal_session

DEFAULT_PORT = 9418
STATUS = {"supported": "证据支持", "multiple": "多项瓶颈", "insufficient": "证据不足"}
PLANNERS = {"local": "本地规则", "model": "模型 Function Calling", "local_fallback": "模型降级至本地规则"}
console = Console(highlight=False)
errors = Console(stderr=True, highlight=False)


def table(title: str, columns: tuple[str, ...], rows) -> None:
    view = Table(title=title, title_justify="left", header_style="bold cyan", expand=False)
    for column in columns:
        view.add_column(column, overflow="fold")
    for row in rows:
        view.add_row(*(Text(str(value)) for value in row))
    console.print(view)


def show_result(result: dict, output_json: bool = False) -> None:
    if output_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    console.print(Text(f"{STATUS[result['status']]}  ·  {result['summary']}", style="bold cyan"))
    console.print(Text(f"规划：{PLANNERS[result['planner']]}  ·  {result['tool_calls']} 次工具调用"))
    table("执行轨迹", ("角色", "步骤", "结果", "用时"),
          ((step["role"], step["operation"], step["detail"], f"{step['elapsed_ms']} ms")
           for step in result["trace"]))
    citations = set(result["citations"])
    evidence = []
    for item in result["evidence"]:
        if item["id"] not in citations:
            continue
        detail = (f"{item['baseline']:g} → {item['current']:g} {item['unit']}"
                  if item["kind"] == "metric" else item["detail"])
        evidence.append((item["id"], item["title"], detail))
    if evidence:
        table("引用证据", ("编号", "项目", "内容"), evidence)
    for advice in result["recommendations"]:
        console.print(Text("下一步  " + advice))
    for item in result["unverified"]:
        console.print(Text("待查线索  " + item))
    if result["memory"]:
        previous = result["memory"][0]
        console.print(Text("上次人工确认  " + previous["summary"] + "  " + previous["note"]))
    console.print(Text("运行编号  " + result["id"], style="dim"))


def show_tool_step(event: dict) -> None:
    role, operation = event["role"], event["operation"]
    if role == "模型" and "args" in event:
        arguments = json.dumps(event["args"], ensure_ascii=False)
        console.print(Text(f"模型 → {operation} {arguments}", style="bold cyan"))
        return
    elapsed = f" · {event['elapsed_ms']:.0f} ms" if operation == "model_call" else ""
    console.print(Text(f"{role} · {event['detail']}{elapsed}", style="bright_black"))
    for fact in event.get("model_review", []):
        label = "支持" if fact["side"] == "support" else "反证"
        title = fact.get("title", fact["cause"])
        console.print(Text(f"  模型引用{label} · {title} · {fact['detail']} [{fact['source']}/{fact['evidence']}]"))
    for item in event.get("records", []):
        if item["kind"].startswith("instance_"):
            console.print(Text(f"  {event['scope']}/{item['id']}  {item['title']}", style="bold cyan"))
            for line in evidence_lines(item, with_queries=True):
                console.print(Text("    " + line))
            continue
        if item["kind"] == "metric":
            description = f"{item['baseline']:g} → {item['current']:g} {item['unit']}"
        else:
            description = item["detail"]
        console.print(Text(f"  {event['scope']}/{item['id']}  {item['title']}  {description}"))
        if item.get("query"):
            console.print(Text("    PromQL  " + item["query"], style="dim"))


def converse(args) -> None:
    if args.verify_run and args.question is None:
        args.question = "/verify"
    with terminal_session(args) as session:
        if args.question is None and not args.plain and sys.stdin.isatty() and sys.stdout.isatty():
            from .console_ui import TriageConsole

            TriageConsole(session).run()
            return
        console.print(Text(f"{session.engine_label(args.question)} · {session.label}", style="bold cyan"))
        console.print("输入 /sources 查看来源，/verify 复测恢复，/exit 退出")
        previous = None
        while True:
            try:
                question = args.question if args.question is not None else input("\n问题 > ")
            except (EOFError, KeyboardInterrupt):
                break
            question = question.strip()
            if question in ("/exit", "/退出"):
                break
            if question == "/sources":
                table("当前可用来源", ("ID", "类型或标题"), session.inventory())
            elif 1 <= len(question) <= 600:
                try:
                    result = session.run(question, show_tool_step, previous)
                    previous = result
                    if result["answer"]:
                        console.print(Text("\n模型回答  " + result["answer"]))
                    status_colors = {"not_recovered": "bold red", "insufficient": "bold yellow"}
                    console.print(Text("\n证据复核  " + result["conclusion"],
                                       style=status_colors.get(result.get("recovery_status"), "bold green")))
                    for advice in result.get("recommendations", []):
                        console.print(Text("处置建议  " + advice))
                    if result["id"]:
                        console.print(Text("运行编号  " + result["id"], style="dim"))
                except APIError as error:
                    errors.print(Text(f"模型请求失败（{type(error).__name__}）。", style="red"))
                    if args.question is not None:
                        raise ValueError("未得到模型调查结果。") from error
                except ValueError as error:
                    if args.question is not None:
                        raise
                    errors.print(Text(str(error), style="red"))
            elif question or args.question is not None:
                errors.print(Text("输入 1 到 600 个字符的问题。", style="red"))
                if args.question is not None:
                    raise ValueError("问题长度不符合要求。")
            if args.question is not None:
                break


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="triage", description="在终端诊断大模型推理事件。")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("cases", help="列出可运行的演练案例")
    chat = commands.add_parser("ask", help="打开终端值班台，直接向 Prometheus 取证")
    chat.add_argument("question", nargs="?", help="直接执行一个问题，省略时进入交互会话")
    chat.add_argument("--snapshot", type=Path, action="append", default=[], help="加载自有监控快照，可以重复指定")
    chat.add_argument("--remote", action="store_true", help="显式使用已配置的远程模型")
    chat.add_argument("--workflow", choices=("auto", "ops", "inference"), default="auto",
                      help="自动分流、通用运维或推理专项")
    chat.add_argument("--no-model", action="store_true", help="使用知识库和只读工具执行流程，无需接入模型")
    chat.add_argument("--prometheus", help="Prometheus 服务地址，缺省为 http://127.0.0.1:9098")
    chat.add_argument("--server", help="团队值班台 HTTPS 地址，使用 TRIAGE_ACCESS_TOKEN 登录")
    chat.add_argument("--service", help="团队服务目录中的范围编号或别名")
    chat.add_argument("--job", help="限定一个 Prometheus job")
    chat.add_argument("--window", default="5m", help="当前统计窗口，例如 45s 或 5m")
    chat.add_argument("--baseline-offset", help="基线时间偏移，缺省为相邻的上一窗口")
    chat.add_argument("--at", help="回看指定时点，需包含时区，例如 2026-12-05T14:51:55+08:00")
    chat.add_argument("--verify-run", help="调用模型按已保存计划复测，参数是原调查的运行编号")
    chat.add_argument("--resume-run", help="从本地断点继续一次未完成的实时调查")
    chat.add_argument("--changed-at", help="可选的处置完成时点，需要包含时区")
    chat.add_argument("--plain", action="store_true", help="使用逐行终端输出")
    run = commands.add_parser("run", help="运行演练案例或本地快照")
    run.add_argument("case", nargs="?", choices=tuple(CASES))
    run.add_argument("--snapshot", type=Path, help="监控快照 JSON 文件")
    run.add_argument("--question", help="需要查证的问题")
    run.add_argument("--mode", choices=("local", "model"), default="local")
    run.add_argument("--json", action="store_true", help="输出便于管道处理的 JSON")
    show = commands.add_parser("show", help="查看已保存运行的证据和轨迹")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    approve = commands.add_parser("approve", help="人工确认一条记录并存入事件记忆")
    approve.add_argument("id")
    approve.add_argument("--note", default="")
    memory = commands.add_parser("memory", help="查看已人工确认的事件")
    memory.add_argument("--case", choices=tuple(CASES))
    commands.add_parser("eval", help="运行回归评测")
    incident_replay = commands.add_parser("eval-incident", help="回放脱敏的真实事故窗口和恢复验收")
    incident_replay.add_argument("path", type=Path)
    incident_replay.add_argument("--remote", action="store_true", help="使用已配置的公司模型选择取证工具")
    incident_replay.add_argument("--json", action="store_true")
    serve = commands.add_parser("serve", help="启动 Prometheus 指标端点和本地 API")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    monitor = commands.add_parser("monitor", help="启动本机推理服务并采集真实流式请求指标")
    monitor.add_argument("--port", type=int, default=9422)
    monitor.add_argument("--backend", help="复用已有的本机 llama.cpp API")
    replicas = commands.add_parser("replicas", help="启动两个独立的本机推理实例")
    replicas.add_argument("--weights", type=Path, help="可选的 GGUF 文件路径")
    replicas.add_argument("--device", default="Vulkan0", help="llama.cpp 设备，纯 CPU 使用 none")
    load = commands.add_parser("replica-load", help="向两台本机实例发送真实请求，只对目标副本额外加并发")
    load.add_argument("--target", choices=("replica-a", "replica-b", "both"), default="replica-b")
    load.add_argument("--window", type=int, default=36, help="基线与加压各多少秒")
    load.add_argument("--burst", type=int, default=10, help="每轮额外并发请求数")
    load.add_argument("--output", type=Path, help="原始 JSONL 请求日志的目标目录")
    live_eval = commands.add_parser("eval-live", help="用隔离的真实双实例回归排队、掉线、指标缺失和恢复")
    live_eval.add_argument("--weights", type=Path, help="可选的推理副本 GGUF 权重")
    live_eval.add_argument("--device", default="none", help="副本推理设备，默认使用 CPU，可指定 Vulkan0")
    live_eval.add_argument("--prometheus-bin", type=Path, help="可选的 Prometheus 可执行文件")
    live_eval.add_argument("--output", type=Path, help="回归证据的父目录")
    return root


def main() -> int:
    options = parser()
    args = options.parse_args()
    if args.command is None:
        args = options.parse_args(["ask"])
    if args.command == "serve":
        import uvicorn

        uvicorn.run("triage.web:app", host="127.0.0.1", port=args.port)
        return 0
    if args.command == "cases":
        table("演练案例", ("代号", "事件", "用户看到的现象"),
              ((case.id, case.name, case.symptom) for case in CASES.values()))
        console.print("直接问模型  python -m triage ask")
        return 0
    if args.command == "eval":
        report = replay()
        table(f"回归评测  {report['passed']} / {report['total']}", ("案例", "预期", "实际", "结果"),
              ((case["name"], case["expected"], case["actual"], "通过" if case["passed"] else "失败")
               for case in report["cases"]))
        return int(report["passed"] != report["total"])
    try:
        if args.command == "eval-incident":
            from .pilot_replay import run_replay

            report = run_replay(args.path, args.remote)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                table(report["name"], ("验收项", "结果"),
                      ((name, "通过" if passed else "失败") for name, passed in report["checks"].items()))
                for row in report["evidence"]:
                    console.print(Text(row["detail"]))
            return int(not report["passed"])
        if args.command == "monitor":
            from .inference_monitor import serve_monitor

            serve_monitor(args.port, args.backend)
            return 0
        if args.command == "replicas":
            from .replica_server import DEFAULT_WEIGHTS, serve_replicas

            serve_replicas(args.weights or DEFAULT_WEIGHTS, args.device)
            return 0
        if args.command == "replica-load":
            from .replica_load import run_replica_load

            result = run_replica_load(args.target, args.window, args.burst, args.output)
            return int(result["completed"] != result["total"])
        if args.command == "eval-live":
            from .live_regression import run_live_regression
            from .replica_server import DEFAULT_WEIGHTS

            return int(not run_live_regression(args.weights or DEFAULT_WEIGHTS, args.device, args.prometheus_bin,
                                               args.output, lambda message: console.print(Text(message))))
        if args.command == "ask":
            converse(args)
            return 0
        store = open_store()
        if args.command == "run":
            if bool(args.case) == bool(args.snapshot):
                options.error("请指定一个案例，或使用 --snapshot 指定快照。")
            if args.snapshot:
                case = load_snapshot(args.snapshot)
            else:
                case = CASES[args.case]
            question = args.question if args.question is not None else case.question or SNAPSHOT_QUESTION
            show_result(diagnose_case(case, question, args.mode, store), args.json)
        if args.command == "show":
            result = store.get_run(args.id)
            if result is None:
                raise ValueError("找不到这个运行编号。")
            show_result(result, args.json)
        if args.command == "approve":
            if len(args.note) > 500:
                raise ValueError("复盘备注最多 500 个字符。")
            if not store.approve(args.id, args.note.strip()):
                raise ValueError("事件不存在，或已记入事件记忆。")
            console.print("已写入事件记忆。")
        if args.command == "memory":
            records = store.recall(args.case)
            if records:
                table("已确认事件", ("运行编号", "结论", "人工备注"),
                      ((item["id"], item["summary"], item["note"]) for item in records))
            else:
                console.print("当前没有已确认的事件。")
    except (ValueError, OSError) as error:
        errors.print(Text(str(error), style="red"))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
