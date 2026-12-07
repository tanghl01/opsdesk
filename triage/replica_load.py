"""Send controlled local traffic and log observed results, without inventing metrics."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from time import perf_counter, sleep, time

import httpx

from .local_model import ROOT
from .replica_server import MODEL, PORT, REPLICAS


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).astimezone().isoformat(timespec="milliseconds")


def wait_for(timestamp):
    if (remaining := timestamp - time()) > 0:
        sleep(remaining)


def run_replica_load(target: str, window: int, burst: int, output: Path | None = None, *,
                     base: str = f"http://127.0.0.1:{PORT}", progress=partial(print, flush=True)) -> dict:
    if target not in (*REPLICAS, "both") or not 30 <= window <= 100 or not 4 <= burst <= 14:
        raise ValueError("压力测试只支持本机副本、30–100 秒窗口和每批 4–14 个额外请求。")
    stressed = REPLICAS if target == "both" else (target,)
    with httpx.Client(trust_env=False, timeout=httpx.Timeout(30, connect=3),
                      limits=httpx.Limits(max_keepalive_connections=0)) as client:
        try:
            info = client.get(base + "/health").raise_for_status().json()
        except httpx.HTTPError as error:
            raise ValueError("双实例未启动，请先运行 replicas。") from error
        workers = info.get("replicas", [])
        if {item.get("instance") for item in workers} != set(REPLICAS) or len({item.get("pid") for item in workers}) != 2:
            raise ValueError("压测需要两个不同的真实推理进程。")

        def request(instance: str, phase: str, index: int) -> dict:
            started_at = time()
            timer = perf_counter()
            first = None
            complete = False
            status = "ok"
            payload = {"model": MODEL, "stream": True, "max_tokens": 18, "temperature": 0,
                       "messages": [{"role": "user", "content": f"请求编号 {index:04d}。用两句完整的话解释模型为什么会排队，不要列提纲。"}]}
            try:
                with client.stream("POST", f"{base}/{instance}/v1/chat/completions", json=payload) as response:
                    response.raise_for_status()
                    for line in response.iter_lines():
                        if line == "data: [DONE]":
                            complete = True
                        if first is None and line.startswith("data: {"):
                            chunk = json.loads(line[6:])
                            if chunk.get("choices") and chunk["choices"][0].get("delta", {}).get("content"):
                                first = round((perf_counter() - timer) * 1000, 2)
                if first is None:
                    status = "no_text"
                elif not complete:
                    status = "incomplete_stream"
            except (httpx.HTTPError, ValueError, KeyError) as error:
                status = type(error).__name__
            return {"request": index, "instance": instance, "phase": phase, "started_at": iso(started_at),
                    "ended_at": iso(time()), "ttft_ms": first, "elapsed_ms": round((perf_counter() - timer) * 1000, 2),
                    "status": status, "stream_done": complete}

        with ThreadPoolExecutor(max_workers=burst * len(stressed) + 6) as pool:
            warmups = list(pool.map(lambda instance: request(instance, "warmup", 0), REPLICAS))
            if any(row["status"] != "ok" for row in warmups):
                raise ValueError("至少一个副本预热失败，无法进行同条件压测。")

            # Start after another scrape, excluding the cold-start latency from the baseline.
            start = (int(time()) // 5 + 2) * 5 + 1
            loaded_from, ends = start + window, start + 2 * window
            events = []
            for span_start, phase in ((start, "baseline"), (loaded_from, "control")):
                for offset in range(1, window - 1, 3):
                    events.extend((span_start + offset, instance, phase) for instance in REPLICAS)
            for offset in (4, window // 3, window // 2):
                events.extend((loaded_from + offset, replica, "burst") for replica in stressed for _ in range(burst))
            progress(f"基线 {iso(start)} 至 {iso(loaded_from)}，加压副本 {'、'.join(stressed)}。")
            futures = []
            for index, (due, instance, phase) in enumerate(sorted(events), 1):
                wait_for(due)
                futures.append(pool.submit(request, instance, phase, index))
            rows = [future.result() for future in futures]
    wait_for(ends + 5)
    output = output or ROOT / ".local" / f"replica-run-{int(start)}"
    output.mkdir(parents=True, exist_ok=True)
    requests_path = output / "requests.jsonl"
    requests_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in [*warmups, *rows]), encoding="utf-8")
    result = {"model": info["model"], "workers": workers, "target": target, "window_seconds": window,
              "baseline_start": iso(start), "loaded_from": iso(loaded_from), "at": iso(ends),
              "total": len(rows), "completed": sum(row["status"] == "ok" for row in rows),
              "late_observations": sum(datetime.fromisoformat(row["ended_at"]).timestamp() > ends for row in rows),
              "request_log": str(requests_path)}
    (output / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    progress(json.dumps(result, ensure_ascii=False, indent=2))
    return result
