"""Two independent llama.cpp replicas with separate scrape endpoints."""

from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .inference_monitor import build_gateway
from .local_model import ROOT, Engine, llama_engine

PORT = 9432
REPLICAS = ("replica-a", "replica-b")
MODEL = "Qwen2.5-0.5B-Instruct"
DEFAULT_WEIGHTS = ROOT / ".local" / "models" / "qwen2.5-0.5b-instruct-q4_k_m.gguf"


def replica_engine(weights: Path, device: str, port: int | None = None):
    return llama_engine(MODEL, weights, ctx=1024, threads=2, device=device, gpu_layers=16, port=port)


def replica_app(engines: dict[str, Engine]) -> FastAPI:
    gateways = {replica: build_gateway(engine.url, engine.model, concurrency=4) for replica, engine in engines.items()}

    @asynccontextmanager
    async def lifespan(_app):
        async with AsyncExitStack() as subapps:
            for gateway in gateways.values():
                await subapps.enter_async_context(gateway.router.lifespan_context(gateway))
            yield

    app = FastAPI(title="Local inference replicas", lifespan=lifespan)
    for replica, gateway in gateways.items():
        app.mount("/" + replica, gateway, name=replica)

    @app.get("/health")
    def health():
        replicas = [
            {"instance": replica, "pid": engine.pid, "backend": engine.url,
             "metrics": f"/{replica}/metrics", "backend_ready": bool(gateways[replica].state.backend_ready)}
            for replica, engine in engines.items()
        ]
        ready = all(replica["backend_ready"] for replica in replicas)
        return JSONResponse({"status": "ok" if ready else "degraded", "model": MODEL, "replicas": replicas},
                            status_code=200 if ready else 503)
    return app


def serve_replicas(weights: Path = DEFAULT_WEIGHTS, device: str = "Vulkan0") -> None:
    with ExitStack() as stack:
        engines = {replica: stack.enter_context(replica_engine(weights, device)) for replica in REPLICAS}
        uvicorn.run(replica_app(engines), host="127.0.0.1", port=PORT)
