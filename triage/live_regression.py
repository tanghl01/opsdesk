"""Exercise the live diagnostic path in an isolated loopback deployment."""

import json
import os
import shutil
import socket
import subprocess
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from time import monotonic, sleep, time
from traceback import format_exc
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from langchain_openai import ChatOpenAI
from openai import APIError

from .conversation import ask
from .diagnosis import diagnosis_candidates, evidence_plan, overlapping_slowdowns, validate_report
from .instances import evidence_lines, span
from .local_model import ROOT, local_model, loopback_port
from .memory import IncidentStore
from .prometheus import LivePrometheus
from .replica_load import iso, run_replica_load, wait_for
from .replica_server import MODEL, REPLICAS, replica_app, replica_engine
from .session import monitored_model

JOB = "qwen-live-replicas"
TARGET = "replica-b"
PEER = "replica-a"
METRIC = "triage_inference_ttft_seconds_count"
WINDOW = 15


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def wait_until(check, detail, timeout=20):
    end = monotonic() + timeout
    while monotonic() < end:
        try:
            if check():
                return
        except httpx.RequestError:
            pass
        sleep(.25)
    raise ValueError(detail)


class Replicas:
    def __init__(self, stack, weights, device):
        self.contexts = {replica: stack.enter_context(ExitStack()) for replica in REPLICAS}
        self.weights = weights
        self.device = device
        self.engines = {}
        for replica in REPLICAS:
            self.start(replica)

    def start(self, replica):
        previous = self.engines.get(replica)
        port = urlsplit(previous.url).port if previous else None
        self.engines[replica] = self.contexts[replica].enter_context(replica_engine(self.weights, self.device, port))

    def stop(self, replica):
        self.contexts[replica].close()


@contextmanager
def loopback_app(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            require(not thread.is_alive(), "回归网关未在限时内停止。")


def find_prometheus(binary):
    if binary is not None:
        require(binary.is_file(), "找不到 --prometheus-bin 指定的可执行文件。")
        return binary.resolve()
    local = sorted((ROOT / ".local" / "vendor").glob("*/prometheus.exe"), reverse=True)
    installed = shutil.which("prometheus")
    if local:
        return local[0]
    if installed:
        return Path(installed)
    raise ValueError("本机缺少 Prometheus，可使用 --prometheus-bin 指定可执行文件。")


class Lab:
    def __init__(self, folder, gateway_url, client, binary):
        self.folder = folder
        self.gateway = gateway_url
        self.port = loopback_port()
        self.prometheus = f"http://127.0.0.1:{self.port}"
        self.config = folder / "prometheus.yml"
        self.client = client
        self.binary = binary

    def config_text(self, drop=False, unavailable_port=None):
        job = {
            "job_name": JOB,
            "static_configs": [{"targets": [f"127.0.0.1:{unavailable_port}" if unavailable_port and replica == TARGET
                                            else urlsplit(self.gateway).netloc],
                                "labels": {"instance": replica, "metrics_path": f"/{replica}/metrics"}}
                               for replica in REPLICAS],
            "relabel_configs": [{"source_labels": ["metrics_path"], "target_label": "__metrics_path__"},
                                {"action": "labeldrop", "regex": "metrics_path"}],
        }
        if drop:
            job["metric_relabel_configs"] = [{"source_labels": ["instance", "__name__"],
                                               "regex": f"{TARGET};triage_inference_ttft_seconds(_.*)?", "action": "drop"}]
        return json.dumps({"global": {"scrape_interval": "2s", "scrape_timeout": "1s"},
                           "scrape_configs": [job]}, indent=2) + "\n"

    @contextmanager
    def collector(self):
        self.config.write_text(self.config_text(), encoding="utf-8")
        with (self.folder / "prometheus.log").open("wb") as log:
            process = subprocess.Popen([str(self.binary), f"--config.file={self.config}",
                                        f"--storage.tsdb.path={self.folder / 'prometheus-data'}",
                                        f"--web.listen-address=127.0.0.1:{self.port}", "--web.enable-lifecycle"],
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                wait_until(lambda: self.client.get(self.prometheus + "/-/ready").is_success,
                           "回归 Prometheus 未就绪，请检查 prometheus.log。")
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    def query(self, expression, anchor=None):
        params = {"query": expression}
        if anchor is not None:
            params["time"] = anchor
        return self.client.get(self.prometheus + "/api/v1/query", params=params).raise_for_status().json()["data"]["result"]

    def has_ttft(self, replica):
        return bool(self.query(f'{METRIC}{{job="{JOB}",instance="{replica}",request_kind="chat"}}'))

    def backend(self, replica):
        return self.client.get(f"{self.gateway}/{replica}/health").json()["backend_ready"]

    def reload_config(self, *, drop=False, unavailable_port=None):
        temp = self.config.with_suffix(".tmp")
        temp.write_text(self.config_text(drop, unavailable_port), encoding="utf-8")
        temp.replace(self.config)
        self.client.post(self.prometheus + "/-/reload").raise_for_status()

    def scrape_status(self):
        selector = f'job="{JOB}",instance="{TARGET}"'
        rows = self.query(f"up{{{selector}}}")
        return int(rows[0]["value"][1]) if rows else None

    @contextmanager
    def disconnect_scrape(self):
        # Reserve a port without listening so the isolated collector gets a real connection refusal.
        with socket.socket() as blocked:
            blocked.bind(("127.0.0.1", 0))
            try:
                self.reload_config(unavailable_port=blocked.getsockname()[1])
                wait_until(lambda: self.scrape_status() == 0, "未观测到 Prometheus 抓取连接失败。")
                yield
            finally:
                self.reload_config()
                wait_until(lambda: self.scrape_status() == 1 and self.has_ttft(TARGET), "抓取连接未恢复。")

    @contextmanager
    def drop_latency(self):
        try:
            self.reload_config(drop=True)
            wait_until(lambda: not self.has_ttft(TARGET), "Prometheus 未出现预期的 TTFT 采集缺口。")
            yield
        finally:
            self.reload_config()
            wait_until(lambda: self.has_ttft(TARGET), "恢复采集配置后未收到 TTFT 指标。")

    def smoke(self, replica):
        payload = {"model": MODEL, "stream": True, "max_tokens": 10, "temperature": 0,
                   "messages": [{"role": "user", "content": "请用一句话说明绘画的作用。"}]}
        response = self.client.post(f"{self.gateway}/{replica}/v1/chat/completions", json=payload, timeout=12)
        return {"at": iso(time()), "instance": replica, "http": response.status_code,
                "complete": "data: [DONE]" in response.text and '"content":' in response.text}

    def traffic(self, folder):
        start = time()
        rows = []
        with (folder / "requests.jsonl").open("w", encoding="utf-8") as log:
            for index in range(6):
                wait_for(start + index * 2)
                for replica in REPLICAS:
                    row = self.smoke(replica)
                    rows.append(row)
                    log.write(json.dumps(row) + "\n")
                    log.flush()
        wait_for(start + WINDOW + 1)
        return rows


def investigate(lab, model, store, folder, end, window, question, report):
    source = LivePrometheus(lab.prometheus, f"{window}s", None, JOB, end, use_environment=False)
    try:
        with (folder / "terminal.txt").open("w", encoding="utf-8") as log:
            def step(event):
                line = f"{event['role']} · {event['operation']} · {event['detail']}"
                log.write(line + "\n")
                if event["role"] == "模型":
                    report(f"  模型调用 {event['operation']} {json.dumps(event['args'], ensure_ascii=False)}")
                for record in event.get("records", []):
                    log.write(f"{record['id']} {record['title']}\n" + "\n".join(evidence_lines(record, with_queries=True)) + "\n")
                    if record["kind"] == "instance_pressure":
                        report(f"  {record['id']} {record['title']} · {record['detail']}")
                log.flush()

            result = ask(model, question, {}, store, step, live=source)
            log.write(result["conclusion"] + "\n" + "\n".join(f"处置建议 · {item}" for item in result["recommendations"]) + "\n")
        require(result["id"], "模型未取得可保存的 Prometheus 证据。")
        evidence = store.get_run(result["id"])
        write_json(folder / "evidence.json", evidence)
        report(f"  结论校验 {evidence['conclusion_validation']['detail']}")
        for advice in result["recommendations"]:
            report(f"  处置建议 {advice}")
        return evidence
    finally:
        source.close()


def model_used(evidence, *tools):
    return set(tools) <= {entry["operation"] for entry in evidence["trace"] if entry["role"] == "模型"}


def queue_case(lab, model, store, folder, report, both=False):
    load = run_replica_load("both" if both else TARGET, 44 if both else 36, 8 if both else 12, folder, base=lab.gateway,
                            progress=lambda message: report(f"  {message}") if not message.startswith("{") else None)
    require(load["completed"] == load["total"] and load["late_observations"] == 0,
            f"压测完成 {load['completed']} / {load['total']}，超出观测窗 {load['late_observations']} 条。")
    end = datetime.fromisoformat(load["at"]).timestamp()
    question = ("两台副本首字变慢，具体卡在哪？逐台核对入口突发、并发槽位、网关等待、引擎队列和 Prefill。"
                "给出先处理什么、如果效果不足再查什么、处理完怎么验证恢复。") if both else (
                "哪些副本首字变慢？请逐台核对网关排队和引擎等待，列出异常时段与处置建议。")
    evidence = investigate(lab, model, store, folder, end, load["window_seconds"], question, report)
    rows = {item["id"]:item for item in evidence["evidence"]}
    coverage = rows.get("I:coverage", {})
    if both:
        slow = {row["instance"] for row in rows.values() if row.get("slowdown")}
        require(model_used(evidence, "read_instance_ttft", "read_instance_window") and slow == set(REPLICAS),
                "两台副本的首字延迟未均被模型识别为明显升高。")
        findings = {finding["instance"]: finding for finding in evidence["findings"]}
        require(set(findings) == set(REPLICAS) and all(finding["issue"] in ("gateway_queue", "engine_queue")
                and finding["end"] > finding["start"] for finding in findings.values()), "缺少任一变慢副本的排队定位或异常时段。")
        windows = overlapping_slowdowns({row["instance"]: row for row in rows.values() if row["kind"] == "instance_timeline"})
        require(windows, "两台虽然都变慢，但没有取得重叠的异常时间段。")
        write_json(folder / "overlap.json", windows)
        require(evidence["recommendations"], "缺少处置建议。")
        joint = windows[0]
        return f"两台同期排队，重叠时段 {span(joint['start'], joint['end'])}。\n" + "\n".join(
            f"{finding['title']} · {finding['detail']}" for finding in findings.values())
    require(model_used(evidence, "read_instance_ttft", "read_instance_window") and coverage.get("primary") == TARGET,
            "模型未通过实例比较与分段取证定位到受压副本。")
    timeline = next((row for row in rows.values() if row["kind"] == "instance_timeline" and row["instance"] == TARGET), None)
    require(timeline and timeline["periods"], "没取到受压副本的异常时间段。")
    bands = [band for band in timeline["bands"] if band["quality"] == "升高"]
    baseline = timeline["stage_baseline"].get("queue")
    require(baseline is not None and any((band["queue"] or 0) - baseline > 20 and (band["engine_waiting"] or 0) > 0
                                        for band in bands), "异常时段缺少网关等待升高或引擎原生队列证据。")
    peak = max(band["queue"] or 0 for band in bands)
    engine = sum(band["engine_waiting"] or 0 for band in bands)
    selector = f'job="{JOB}",instance="{PEER}"'
    probes = f'triage_inference_engine_queue_probes_total{{{selector},state="waiting"}}'
    expression = f"increase({probes}[{load['window_seconds']}s])"
    control = lab.query(expression, end)
    write_json(folder / "control-evidence.json", {"at": iso(end), "promql": expression, "result": control})
    require(control and float(control[0]["value"][1]) == 0, "对照副本缺少引擎队列探测，或也出现了引擎积压。")
    return (f"{timeline['detail']}。网关 P95 {baseline:g} → {peak:g} ms，引擎有等待约 {engine:.1f} 次探测。"
            f"{PEER} 的引擎等待探测为 0 次。 [{timeline['id']}]")


def health_case(lab, model, store, folder, end, report, status):
    question = {"backend_down": "核对两个副本的后端健康和失败率，判断哪台离线并列证据。",
                "scrape_down": "哪台副本的 Prometheus 抓取断联？结合后端健康与指标覆盖提出排查方案。",
                "metrics_missing": "核对各副本的 TTFT 指标覆盖和后端健康，区分指标缺失与后端离线并列证据。"}[status]
    evidence = investigate(lab, model, store, folder, end, WINDOW, question, report)
    instances = {row['instance']: row for row in evidence["evidence"] if row["kind"] == "instance_health" and "instance" in row}
    peer, target = instances.get(PEER, {}), instances.get(TARGET, {})
    require(model_used(evidence, "read_instance_health") and peer.get("status") == "ready" and target.get("status") == status,
            "模型的健康与采集证据没有区分预期状态。")
    require(any(item["issue"] == status and item["instance"] == TARGET for item in evidence["findings"])
            and evidence["recommendations"], "结论未给出带证据的定位与处置建议。")
    if status == "scrape_down":
        require(target.get("scrape_up") == 0 and peer.get("scrape_up") == 1, "采集断联未正确归因到单个抓取目标。")
        return f"{TARGET} 的 Prometheus up=0，对照副本 up=1。实际推理独立探测成功。 [{target['id']}]"
    expected = 100 if status == "backend_down" else 0
    require(target.get("scrape_up") == 1 and target.get("failure_percent") == expected and peer.get("failure_percent") == 0,
            "抓取状态或两台副本的失败率与实验请求不符。")
    return f"{iso(end-WINDOW)} 至 {iso(end)}。{TARGET} · {target['detail']} [{target['id']}]"


def outage_case(lab, replicas, model, store, folder, report):
    previous = replicas.engines[TARGET].pid
    try:
        replicas.stop(TARGET)
        wait_until(lambda: not lab.backend(TARGET), "后端停止后健康探测未转为失败。")
        rows = lab.traffic(folder)
        end = time()
        require(all((row["http"] == 502 if row["instance"] == TARGET else row["http"] == 200 and row["complete"])
                    for row in rows), "掉线期间两台副本的请求返回码与预期不符。")
    finally:
        replicas.start(TARGET)
        wait_until(lambda: lab.backend(TARGET), "离线实验结束后，受测副本未恢复就绪。")
    write_json(folder / "replica-recovery.json", {"before_pid": previous, "restored_pid": replicas.engines[TARGET].pid})
    return health_case(lab, model, store, folder, end, report, "backend_down")


def missing_case(lab, model, store, folder, report):
    with lab.drop_latency():
        rows = lab.traffic(folder)
        end = time()
        direct = lab.client.get(f"{lab.gateway}/{TARGET}/metrics").raise_for_status().text
        exported = next((line for line in direct.splitlines() if line.startswith(f'{METRIC}{{request_kind="chat"}}')), None)
        write_json(folder / "exporter-evidence.json", {"at": iso(end), "instance": TARGET, "exported_sample": exported})
        require(all(row["http"] == 200 and row["complete"] for row in rows), "采集缺失时推理请求没有全部成功。")
        require(exported, "后端的指标端点也缺少 TTFT 计数器。")
    return health_case(lab, model, store, folder, end, report, "metrics_missing")


def scrape_case(lab, model, store, folder, report):
    with lab.disconnect_scrape():
        rows = lab.traffic(folder)
        end = time()
        active = lab.client.get(lab.prometheus + "/api/v1/targets").raise_for_status().json()["data"]["activeTargets"]
        target = next(row for row in active if row["labels"].get("instance") == TARGET)
        write_json(folder / "target.json", target)
        require(target["health"] == "down" and target["lastError"], "缺少 Prometheus 连接错误证据。")
        require(all(row["http"] == 200 and row["complete"] for row in rows), "抓取断联时有推理请求失败。")
    return health_case(lab, model, store, folder, end, report, "scrape_down")


def model_failure_case(lab, model, store, folder, report):
    app = FastAPI()
    calls = []

    @app.post("/v1/chat/completions")
    def unavailable():
        calls.append({"at": iso(time()), "status": 503})
        return JSONResponse({"error": {"message": "Validation endpoint unavailable", "type": "service_unavailable"}}, status_code=503)

    with lab.drop_latency():
        rows = lab.traffic(folder)
        end = time()
        require(all(row["http"] == 200 and row["complete"] for row in rows), "模型故障实验期间双副本推理未全部完成。")
    with loopback_app(app) as endpoint:
        wait_until(lambda: lab.client.get(endpoint + "/openapi.json").is_success, "模型故障注入服务未就绪。")
        unavailable_model = ChatOpenAI(model=model.model_name, api_key="isolated-regression", base_url=endpoint + "/v1",
                                       max_retries=0, timeout=3, http_client=lab.client)
        evidence = investigate(lab, unavailable_model, store, folder, end, WINDOW,
                               "哪台副本缺少 TTFT 指标？核对健康和采集并给出处置建议。", report)
    write_json(folder / "model-http.json", calls)
    require(calls and evidence["planner"] == "local_fallback" and evidence["conclusion_validation"]["mode"] == "model_unavailable",
            "真实 HTTP 503 未触发可追溯的降级取证。")
    require(any(item["instance"] == TARGET and item["issue"] == "metrics_missing" for item in evidence["findings"])
            and evidence["recommendations"], "模型不可用时没有交付正确的实测定位与处置建议。")
    return f"模型端点实际返回 HTTP 503。只读降级仍定位 {TARGET} 的 TTFT 缺失，并输出采集恢复方案。"


def validation_case(root, folder):
    checked_reports = [(root / name / "evidence.json") for name in ("outage", "missing", "scrape", "queue", "both")]
    accepted = [path for path in checked_reports if path.exists()
                and json.loads(path.read_text(encoding="utf-8"))["conclusion_validation"]["mode"] == "accepted"]
    require(accepted, "真实诊断模型没有提交通过逐字段校验的报告。")
    source = accepted[0]
    data = json.loads(source.read_text(encoding="utf-8"))
    rows = {}
    for row in data["evidence"]:
        rows.setdefault(row["source"], {})[row["id"]] = row
    candidates = diagnosis_candidates(rows)
    expected = {"findings": evidence_plan(candidates)}
    require(candidates and validate_report(json.dumps(expected), candidates), "实测证据的正确报告未通过校验。")
    errors = {}
    for field in ("instance", "start", "end", "values"):
        changed = json.loads(json.dumps(expected))
        finding = changed["findings"][0]
        if field == "values":
            metric = next(iter(finding["values"]))
            finding["values"][metric] += 1
        elif field == "instance":
            finding[field] = "unverified-replica"
        else:
            finding[field] += 1
        try:
            validate_report(json.dumps(changed), candidates)
        except ValueError as error:
            errors[field] = str(error)
    write_json(folder / "evidence.json", {"source": str(source), "accepted_model_reports": [path.parent.name for path in accepted],
                                         "passed": expected, "rejected": errors})
    require(len(errors) == 4, "有篡改的实例、时段或数值仍通过校验。")
    return "实测实例、时间、数值原样通过，篡改实例、起点、终点和数值均被拦截。"


def restore(lab, replicas, folder):
    for replica in REPLICAS:
        if not lab.backend(replica):
            replicas.stop(replica)
            replicas.start(replica)
            wait_until(lambda: lab.backend(replica), f"恢复后 {replica} 未就绪。")
    def config_restored():
        loaded = lab.client.get(lab.prometheus + "/api/v1/status/config").raise_for_status().json()["data"]["yaml"]
        return "metric_relabel_configs:" not in loaded and lab.config.read_text(encoding="utf-8") == lab.config_text()

    if not config_restored():
        lab.reload_config()
    require(config_restored(), "Prometheus 未加载恢复后的采集配置。")
    wait_until(lambda: all(lab.has_ttft(replica) for replica in REPLICAS), "恢复后缺少副本 TTFT 指标。")
    rows = [lab.smoke(replica) for replica in REPLICAS]
    require(all(row["http"] == 200 and row["complete"] for row in rows), "恢复后两台副本未通过实际推理验证。")
    write_json(folder / "evidence.json", {"config_restored": True, "requests": rows,
                                         "replicas": {name: engine.pid for name, engine in replicas.engines.items()}})
    return "双副本重新通过真实推理，Prometheus 已恢复采集两个实例的 TTFT。"


def run_live_regression(weights, device, binary, output, report):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
    folder = (output or ROOT / ".local" / "live-regression").resolve() / timestamp
    folder.mkdir(parents=True)
    results = []
    report(f"实时回归 · 临时双实例与独立 Prometheus\n证据目录 {folder}")

    def check(name, title, action):
        target = folder / name
        target.mkdir()
        report(f"\n运行 {title}")
        started = monotonic()
        try:
            detail = action(target)
            passed = True
        except Exception as error:
            detail = f"{type(error).__name__} · {error}"
            (target / "error.txt").write_text(format_exc(), encoding="utf-8")
            passed = False
        result = {"name": name, "title": title, "passed": passed, "detail": detail,
                  "elapsed_seconds": round(monotonic()-started, 2), "directory": str(target)}
        results.append(result)
        write_json(folder / "summary.json", results)
        report(f"{'通过' if passed else '失败'}  {title} · {detail}\n  证据 {target}")

    try:
        with ExitStack() as stack:
            executable = find_prometheus(binary)
            model = monitored_model() or stack.enter_context(local_model())
            store = IncidentStore(folder / "evidence.sqlite3")
            client = stack.enter_context(httpx.Client(timeout=5, trust_env=False))
            replicas = Replicas(stack, weights, device)
            lab = Lab(folder, stack.enter_context(loopback_app(replica_app(replicas.engines))), client, executable)
            stack.enter_context(lab.collector())
            wait_until(lambda: all(lab.has_ttft(replica) for replica in REPLICAS), "回归副本的指标未正常进入 Prometheus。")
            report(f"诊断模型 {model.model_name} · 推理进程 {', '.join(str(engine.pid) for engine in replicas.engines.values())}")
            try:
                check("queue", "单台排队", lambda target: queue_case(lab, model, store, target, report))
                check("outage", "单台掉线", lambda target: outage_case(lab, replicas, model, store, target, report))
                check("missing", "指标缺失", lambda target: missing_case(lab, model, store, target, report))
                check("both", "两台同时变慢", lambda target: queue_case(lab, model, store, target, report, both=True))
                check("scrape", "Prometheus 抓取断联", lambda target: scrape_case(lab, model, store, target, report))
                check("model", "模型调用失败", lambda target: model_failure_case(lab, model, store, target, report))
                check("validation", "故障结论校验", lambda target: validation_case(folder, target))
            finally:
                check("recovery", "恢复检查", lambda target: restore(lab, replicas, target))
    except (ValueError, OSError, httpx.HTTPError, APIError) as error:
        results.append({"name": "runtime", "title": "回归环境", "passed": False, "detail": str(error)})
        report(f"失败  回归环境 · {error}")
    finally:
        write_json(folder / "summary.json", results)
    passed = sum(row["passed"] for row in results if row["name"] in ("queue", "outage", "missing", "both", "scrape", "model"))
    report(f"\n场景 {passed}/6 通过 · 汇总 {folder / 'summary.json'}")
    return passed == 6 and all(row["passed"] for row in results)
