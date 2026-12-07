"""Local FastAPI console and JSON API."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from .cases import CASES
from .desk import create_router
from .eval import replay
from .flow_progress import dashboard_url
from .metrics import prometheus_payload
from .oidc import IdentityUnavailable, REFRESH_BACKOFF_SECONDS
from .ops_catalog import PROBES
from .pilot import check_access_token, load_catalog
from .pilot_session import PilotRequest, pilot_stream, resolve_request
from .service import SNAPSHOT_QUESTION, ModelUnavailable, Snapshot, diagnose_case, open_store
from .team_desk import TEAM_QUEUE_READY, check_session_identity, create_team_router, team_queue_status

store = open_store()
app = FastAPI(title="Inference Triage Agent")
app.include_router(create_router(store))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    if request.url.path.startswith(("/api/opsdesk/", "/api/team/")):
        details = [".".join(map(str, item["loc"][1:])) + "：" + item["msg"] for item in error.errors()]
        return JSONResponse({"detail": "；".join(details)}, status_code=422)
    return await request_validation_exception_handler(request, error)

DESK = Path(__file__).resolve().parents[1] / "opsdesk-ui" / "dist"
if (DESK / "assets").is_dir():
    app.mount("/opsdesk/assets", StaticFiles(directory=DESK / "assets"), name="opsdesk-assets")


@app.get("/opsdesk", include_in_schema=False)
@app.get("/opsdesk/", include_in_schema=False)
def desk_page():
    if not (DESK / "index.html").is_file():
        raise HTTPException(503, "请在项目目录运行 npm --prefix opsdesk-ui ci 和 npm --prefix opsdesk-ui run build。")
    return FileResponse(DESK / "index.html", headers={"Cache-Control": "no-store"})


def bearer(value):
    scheme, _, token = (value or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def local_only():
    if os.environ.get("TRIAGE_CATALOG"):
        raise HTTPException(404)


def monitor_access(authorization: str | None = Header(default=None),
                   access_key: str | None = Header(default=None, alias="X-OpsDesk-Session")):
    catalog = load_catalog()
    if catalog is None:
        return None, None
    try:
        identity = check_access_token(bearer(authorization))
    except IdentityUnavailable as error:
        raise HTTPException(503, str(error), headers={"Retry-After": str(REFRESH_BACKOFF_SECONDS)}) from error
    except PermissionError as error:
        raise HTTPException(401, str(error), headers={"WWW-Authenticate": "Bearer"}) from error
    check_session_identity(access_key, identity)
    return catalog, identity


app.include_router(create_team_router(store, monitor_access))


def visible_scopes(access):
    catalog, identity = access
    return {item.id for item in catalog.services if identity.can_access(item)} if catalog else None


class DiagnosisRequest(BaseModel):
    case_id: str
    question: str = Field(min_length=1, max_length=600)
    mode: Literal["local", "model"] = "local"
    snapshot: Snapshot | None = None


class ReviewRequest(BaseModel):
    note: str = Field(default="", max_length=500)


@app.get("/", include_in_schema=False)
def home():
    return {"service": "Inference Triage Agent", "terminal": "python -m triage",
            "metrics": "/metrics", "monitor": "/monitor", "api": "/docs", "grafana": dashboard_url()}


@app.get("/healthz", include_in_schema=False)
def health():
    check = "frontend"
    try:
        if not (DESK / "index.html").is_file() or not any((DESK / "assets").glob("*.js")):
            return JSONResponse({"status": "not_ready", "check": check}, status_code=503)
        check = "database"
        with closing(store.connect()) as db:
            db.execute("SELECT id FROM team_event LIMIT 1").fetchone()
            version, = db.execute("PRAGMA user_version").fetchone()
        check = "catalog"
        mode = "team" if load_catalog() else "local"
        check = "release"
        manifest = DESK.parents[1] / "release_manifest.json"
        release_data = manifest.read_bytes() if manifest.is_file() else None
        release = json.loads(release_data)["version"] if release_data is not None else "workspace"
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError):
        return JSONResponse({"status": "not_ready", "check": check}, status_code=503)
    result = {"status": "ready", "release": release, "schema": version, "mode": mode}
    if release_data is not None:
        result["release_manifest_sha256"] = sha256(release_data).hexdigest()
    return result


@app.get("/readyz", include_in_schema=False)
def ready(request: Request):
    result = health()
    if isinstance(result, Response) or result["mode"] != "team":
        return result
    queue = team_queue_status(request.app)
    if queue not in TEAM_QUEUE_READY:
        return JSONResponse({"status": "not_ready", "check": "worker", "queue": queue}, status_code=503)
    return {**result, "queue": queue}


@app.get("/api/team/health", include_in_schema=False)
def team_health(access=Depends(monitor_access)):
    if access[0] is None:
        raise HTTPException(404)
    result = health()
    response = result if isinstance(result, Response) else JSONResponse(result)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/metrics", include_in_schema=False)
def metrics(authorization: str | None = Header(default=None)):
    if os.environ.get("TRIAGE_CATALOG"):
        configured = os.environ.get("TRIAGE_METRICS_TOKEN", "")
        if not configured or not compare_digest(bearer(authorization).encode(), configured.encode()):
            raise HTTPException(401)
    return Response(prometheus_payload(store), headers={"Content-Type": CONTENT_TYPE_LATEST})


@app.get("/monitor", include_in_schema=False)
def monitor_page():
    return RedirectResponse(dashboard_url(), headers={"Cache-Control": "no-store"})


@app.get("/api/monitor/flows")
def monitor_flows(access=Depends(monitor_access)):
    return JSONResponse(store.monitor_flows(visible_scopes(access)), headers={"Cache-Control": "no-store"})


@app.get("/api/monitor/flows/{flow_id}")
def monitor_events(flow_id: str, after: int = Query(default=0, ge=0), access=Depends(monitor_access)):
    flow = next((row for row in store.monitor_flows(visible_scopes(access)) if row["id"] == flow_id), None)
    if not flow:
        raise HTTPException(404)
    events = store.monitor_events(flow_id, after)
    if not events and after == 0 and flow["result_id"]:
        archived = store.get_run(flow["result_id"])
        if archived:
            evidence = archived.get("evidence", [])
            events = [{"seq": 1, "role": "取证员", "operation": "archived_evidence",
                       "detail": "已存档的调查证据", "scope": flow["target_job"], "records": evidence},
                      {"seq": 2, "role": "结论", "operation": "report", "detail": archived["summary"],
                       "recovery_status": archived.get("recovery_status"),
                       "recommendations": archived.get("recommendations", [])}]
    return JSONResponse({"flow": flow, "events": events}, headers={"Cache-Control": "no-store"})


@app.get("/api/pilot/services")
def pilot_services(access=Depends(monitor_access)):
    catalog, identity = access
    if not catalog:
        raise HTTPException(404)
    return [{"id": item.id, "name": item.name, "can_operate": item.can_operate(identity)}
            for item in catalog.services if identity.can_access(item)]


@app.get("/api/pilot/catalog")
def pilot_catalog(access=Depends(monitor_access)):
    catalog, identity = access
    if not catalog:
        raise HTTPException(404)
    scopes = [item for item in catalog.services if identity.can_access(item)]
    visible = {item.id for item in scopes}

    def public(item):
        _, environment, cluster, namespace = item.id.split("/")
        bindings = item.metric_bindings()
        assigned = item.resolved_metric_probes()
        return {"id": item.id, "name": item.name, "environment": environment, "cluster": cluster,
                "namespace": namespace, "owner": item.owner_team, "can_operate": item.can_operate(identity),
                "scope_revision": item.revision(),
                "dependencies": [identifier for identifier in item.dependencies if identifier in visible],
                "sources": {key: {"labels": (bindings["default"] if key == "prometheus" else value).labels,
                                  "tags": value.tags} for key, value in item.sources.items()},
                "metric_targets": [{"id": name, "labels": binding.labels,
                                    "probes": [PROBES[key].title for key, target in assigned.items() if target == name]}
                                   for name, binding in bindings.items() if name != "default"],
                "recovery_profile": item.recovery_profile,
                "recovery": [{**rule.model_dump(), "title": PROBES[rule.probe].title,
                              "sample_title": PROBES[rule.sample_probe].title} for rule in item.recovery]}

    return {"services": [public(item) for item in scopes]}


@app.post("/api/pilot/run")
def pilot_run(payload: PilotRequest, access=Depends(monitor_access)):
    catalog, identity = access
    if not catalog:
        raise HTTPException(404)
    try:
        scope, prior = resolve_request(catalog, identity, payload, store)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return StreamingResponse(pilot_stream(payload, identity, scope, prior, store), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/cases", dependencies=[Depends(local_only)])
def cases():
    return {
        "model_ready": bool(os.environ.get("TRIAGE_MODEL") and os.environ.get("TRIAGE_API_KEY")),
        "cases": [{"id": case.id, "name": case.name, "symptom": case.symptom, "question": case.question,
                   "metrics": {key: asdict(metric) for key, metric in case.metrics.items()}}
                  for case in CASES.values()],
    }


@app.post("/api/snapshot", dependencies=[Depends(local_only)])
def load_snapshot(snapshot: Snapshot):
    case = snapshot.to_case()
    return {"id": case.id, "name": case.name, "symptom": case.symptom,
            "question": SNAPSHOT_QUESTION,
            "metrics": {key: asdict(metric) for key, metric in case.metrics.items()}}


@app.post("/api/diagnose", dependencies=[Depends(local_only)])
def diagnose(request: DiagnosisRequest):
    case = request.snapshot.to_case() if request.snapshot else CASES.get(request.case_id)
    if case is None or case.id != request.case_id:
        raise HTTPException(404, "找不到这个演示事件。")
    try:
        return diagnose_case(case, request.question, request.mode, store)
    except ModelUnavailable as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.post("/api/runs/{run_id}/approve", dependencies=[Depends(local_only)])
def approve(run_id: str, request: ReviewRequest):
    if not store.approve(run_id, request.note.strip()):
        raise HTTPException(409, "事件不存在，或已记入事件记忆。")
    return {"saved": True}


@app.get("/api/memory", dependencies=[Depends(local_only)])
def memory():
    return {"records": store.recall()}


@app.post("/api/evaluate", dependencies=[Depends(local_only)])
def evaluate():
    return replay()
