"""A local inference gateway that measures real streaming requests."""

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext, suppress
from time import perf_counter
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.parser import text_string_to_metric_families

from .local_model import MODEL_NAME, local_model

DEFAULT_PORT = 9422
MODEL_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
BUCKETS = (.0001, .001, .01, .025, .05, .075, .1, .15, .2, .3, .5, .75, 1, 1.5, 2, 3, 5, 8, 12, 20, 40, 80)
FAILURE_OUTCOMES = "backend_unavailable|timeout|upstream_error|stream_error"


def build_gateway(backend: str, model_name: str = MODEL_NAME, *, concurrency: int = 1) -> FastAPI:
    registry = CollectorRegistry()

    def latency(name: str, description: str) -> Histogram:
        return Histogram(name, description, ["request_kind"], registry=registry, buckets=BUCKETS)

    ttft = latency("triage_inference_ttft_seconds", "Wall time from admission request to the first non-empty streamed content.")
    queue = latency("triage_inference_gateway_queue_seconds", "Time waiting for gateway admission, before dispatch to the engine.")
    prefill = latency("triage_inference_prefill_seconds", "Prompt evaluation time reported by the llama.cpp backend.")
    itl = latency("triage_inference_itl_seconds", "Arrival interval of nonempty streamed content chunks.")
    input_chars = Histogram("triage_inference_input_characters", "Characters in request message content.",
                            ["request_kind"], buckets=(16, 64, 256, 1024, 4096, 8192, 32768), registry=registry)
    requests = Counter("triage_inference_requests_total", "Completed gateway requests by outcome.",
                       ["request_kind", "outcome"], registry=registry)
    arrivals = Counter("triage_inference_arrivals_total", "Requests admitted to the gateway wait path.",
                       ["request_kind"], registry=registry)
    waiting_at_gate = Gauge("triage_inference_gateway_waiting", "Requests waiting for gateway admission.", registry=registry)
    in_flight = Gauge("triage_inference_gateway_inflight", "Requests holding a gateway slot, including streaming.", registry=registry)
    capacity = Gauge("triage_inference_gateway_capacity", "Configured gateway slot count.", registry=registry)
    capacity.set(concurrency)
    ready = Gauge("triage_inference_backend_ready", "1 when the engine health probe returns ready.", registry=registry)
    depth = Gauge("triage_inference_engine_queue_depth", "Deferred requests reported by the engine; NaN if unavailable.", registry=registry)
    queue_probes = Counter("triage_inference_engine_queue_probes_total", "Successful native queue observations by state.",
                           ["state"], registry=registry)
    for kind in ("chat", "tools"):
        arrivals.labels(kind)
        for histogram in (ttft, queue, prefill, itl, input_chars):
            histogram.labels(kind)
        for outcome in ("success", "rejected", "cancelled", *FAILURE_OUTCOMES.split("|")):
            requests.labels(kind, outcome)
    for state in ("idle", "waiting"):
        queue_probes.labels(state)
    depth.set(float("nan"))
    gate = asyncio.Semaphore(concurrency)
    origin = backend.removesuffix("/v1")

    def release_slot():
        in_flight.dec()
        gate.release()

    async def observe_engine(app: FastAPI, probe: httpx.AsyncClient):
        # The engine metrics call can stall under load. Keep readiness probes independent.
        async def poll_health():
            while True:
                try:
                    response = await probe.get(origin + "/health")
                    app.state.backend_ready = response.status_code == 200 and response.json().get("status") == "ok"
                except (httpx.HTTPError, ValueError, AttributeError):
                    app.state.backend_ready = 0
                ready.set(app.state.backend_ready)
                app.state.first_probe.set()
                await asyncio.sleep(.5)

        async def poll_depth():
            while True:
                try:
                    response = await probe.get(origin + "/metrics")
                    response.raise_for_status()
                    waiting = next(sample.value for family in text_string_to_metric_families(response.text)
                                   for sample in family.samples if sample.name == "llamacpp:requests_deferred")
                    depth.set(waiting)
                    queue_probes.labels("waiting" if waiting > 0 else "idle").inc()
                except (httpx.HTTPError, ValueError, StopIteration):
                    depth.set(float("nan"))
                await asyncio.sleep(.5)

        await asyncio.gather(poll_health(), poll_depth())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with (httpx.AsyncClient(timeout=httpx.Timeout(110, connect=4), trust_env=False) as client,
                    httpx.AsyncClient(timeout=1, trust_env=False) as probe):
            app.state.client = client
            app.state.backend_ready = False
            app.state.first_probe = asyncio.Event()
            observer = asyncio.create_task(observe_engine(app, probe))
            try:
                await app.state.first_probe.wait()
                yield
            finally:
                observer.cancel()
                with suppress(asyncio.CancelledError):
                    await observer

    app = FastAPI(title="Local measured Qwen", lifespan=lifespan)

    @app.get("/health")
    def health():
        backend_ready = bool(app.state.backend_ready)
        body = {"status": "ok" if backend_ready else "degraded", "backend_ready": backend_ready,
                "service": "triage-inference-monitor", "model": model_name}
        return Response(json.dumps(body), status_code=200 if backend_ready else 503, media_type="application/json")

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @app.post("/v1/chat/completions")
    async def completions(payload: dict):
        kind = "tools" if payload.get("tools") else "chat"
        if len(json.dumps(payload, ensure_ascii=False)) > 160_000:
            requests.labels(kind, "rejected").inc()
            raise HTTPException(413, "Request too large")
        started = perf_counter()
        streaming = payload.get("stream") is True
        arrivals.labels(kind).inc()
        waiting_at_gate.inc()
        try:
            async with asyncio.timeout(15):
                await gate.acquire()
        except TimeoutError as error:
            queue.labels(kind).observe(perf_counter() - started)
            requests.labels(kind, "timeout").inc()
            raise HTTPException(504, "Gateway queue deadline exceeded.") from error
        except asyncio.CancelledError:
            requests.labels(kind, "cancelled").inc()
            raise
        finally:
            waiting_at_gate.dec()
        in_flight.inc()
        queue.labels(kind).observe(perf_counter() - started)
        try:
            upstream = await app.state.client.send(
                app.state.client.build_request("POST", backend + "/chat/completions", json=payload), stream=streaming,
            )
        except (httpx.HTTPError, asyncio.CancelledError) as error:
            release_slot()
            if isinstance(error, asyncio.CancelledError):
                requests.labels(kind, "cancelled").inc()
                raise
            if isinstance(error, httpx.TimeoutException):
                requests.labels(kind, "timeout").inc()
                raise HTTPException(504, "Local inference backend timed out.") from error
            requests.labels(kind, "backend_unavailable").inc()
            raise HTTPException(502, "Local inference backend is unavailable.") from error
        if not streaming or not upstream.is_success:
            outcome = "stream_error"
            try:
                body = await upstream.aread()
                outcome = "success" if upstream.is_success else "rejected" if 400 <= upstream.status_code < 500 else "upstream_error"
                return Response(body, upstream.status_code, media_type=upstream.headers.get("content-type", "application/json"))
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except httpx.TimeoutException as error:
                outcome = "timeout"
                raise HTTPException(504, "Local inference backend timed out.") from error
            except httpx.HTTPError as error:
                raise HTTPException(502, "Local inference response ended early.") from error
            finally:
                requests.labels(kind, outcome).inc()
                release_slot()
                await upstream.aclose()

        async def stream():
            emitted = False
            last = None
            reported_prefill = False
            outcome = "stream_error"
            try:
                async for line in upstream.aiter_lines():
                    if line == "data: [DONE]" and emitted:
                        outcome = "success"
                    if line.startswith("data: ") and line != "data: [DONE]":
                        try:
                            chunk = json.loads(line[6:])
                            delta = chunk["choices"][0].get("delta", {}) if chunk.get("choices") else {}
                            if delta.get("content") or delta.get("tool_calls"):
                                now = perf_counter()
                                if not emitted:
                                    ttft.labels(kind).observe(now - started)
                                    chars = sum(len(message["content"]) for message in payload.get("messages", [])
                                                if isinstance(message, dict) and isinstance(message.get("content"), str))
                                    input_chars.labels(kind).observe(chars)
                                    emitted = True
                                elif last is not None:
                                    itl.labels(kind).observe(now - last)
                                last = now
                            prompt_ms = chunk.get("timings", {}).get("prompt_ms")
                            if emitted and not reported_prefill and isinstance(prompt_ms, (int, float)) and prompt_ms >= 0:
                                prefill.labels(kind).observe(prompt_ms / 1000)
                                reported_prefill = True
                        except (TypeError, ValueError, KeyError):
                            pass
                    yield (line + "\n").encode("utf-8")
            except (asyncio.CancelledError, GeneratorExit):
                outcome = "cancelled"
                raise
            except httpx.TimeoutException:
                outcome = "timeout"
            finally:
                requests.labels(kind, outcome).inc()
                release_slot()
                await upstream.aclose()

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


def serve_monitor(port: int, backend: str | None) -> None:
    address = urlsplit(backend) if backend else None
    if address and (address.scheme != "http" or address.hostname not in ("localhost", "127.0.0.1")
                    or address.username or address.query or address.fragment or address.path.rstrip("/") != "/v1"):
        raise ValueError("--backend 需使用本机 llama.cpp 的 http://127.0.0.1:端口/v1 地址。")
    with (local_model() if backend is None else nullcontext(None)) as model:
        target = backend.rstrip("/") if backend else str(model.openai_api_base).rstrip("/")
        uvicorn.run(build_gateway(target), host="127.0.0.1", port=port)
