"""Same-origin API and static dashboard assets."""

from contextlib import asynccontextmanager
from pathlib import Path
import platform
import time
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Request, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dashboard.models import Input, JobInput, Schedule, utc_iso
from dashboard.orchestration_api import orchestration_router
from dashboard.plans import PlanError
from dashboard.project_catalog import read_catalog, validate_project
from dashboard.scheduler import Scheduler
from dashboard.session_guards import SessionGuards
from dashboard.store import JobConflict, MissingJob, Store
from monitor import lock_job


WEB = Path(__file__).resolve().parents[1] / "web" / "dist"
HOSTS = ("127.0.0.1", "localhost")


class GuardInput(Input):
    thread_id: UUID
    resume_on_quota: bool = True


class GuardStart(Input):
    prompt: str = Field(min_length=1, max_length=20000)
    previous_turn_id: str | None = Field(default=None, min_length=1, max_length=256)
    resume_on_quota: bool | None = None


class GuardInterrupt(Input):
    turn_id: str = Field(min_length=1, max_length=256)


class JobAction(Input):
    retry_interrupted_turn: UUID | None = None


def create_app(data_dir: Path, codex="codex", *, runner=None, quota_reader=None,
               start_scheduler=True, web_dir=WEB, thread_reader=None, guard_options=None):
    store = Store(data_dir)
    scheduler_options = {"quota_reader": quota_reader}
    if runner is not None:
        scheduler_options["runner"] = runner
    scheduler = Scheduler(store, codex, **scheduler_options)
    guard_settings = ({"thread_reader": thread_reader} if thread_reader else {}) | (guard_options or {})
    guards = SessionGuards(store, codex, **guard_settings)

    @asynccontextmanager
    async def lifespan(_app):
        with lock_job(data_dir / "dashboard.lock"):
            store.initialize()
            if start_scheduler:
                scheduler.open()
                guards.open()
            try:
                yield
            finally:
                if start_scheduler:
                    guards.close()
                    scheduler.close()

    app = FastAPI(title="Codex 监测控制台", lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=HOSTS)

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if (origin and origin != expected) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "当前来源无法控制本机任务"}, status_code=403)
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type != "application/json":
                return JSONResponse({"detail": "任务操作需要 JSON 请求"}, status_code=415)
        response = await call_next(request)
        response.headers["x-content-type-options"] = "nosniff"
        if request.url.path.startswith("/api/"):
            response.headers["cache-control"] = "no-store"
        return response

    @app.exception_handler(MissingJob)
    async def missing(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(JobConflict)
    async def conflicting(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(PlanError)
    async def plan_error(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=error.status)

    app.include_router(orchestration_router(store, codex, scheduler.notify, thread_reader))

    @app.get("/api/overview")
    def overview():
        return {"host": platform.node() or "本机", "checked_at": utc_iso(time.time()),
                "quota": store.quota()}

    @app.get("/api/analytics")
    def analytics():
        try:
            from dashboard.analytics import snapshot
            return snapshot(store)
        except Exception:
            return JSONResponse({"detail": "统计暂不可用，任务调度不受影响"}, status_code=503)

    @app.get("/api/jobs")
    def jobs():
        return store.list_jobs()

    @app.get("/api/session-guards/candidates")
    def guard_candidates():
        return guards.candidates()

    @app.get("/api/session-guards/project-catalog")
    def project_catalog():
        return read_catalog(codex)

    @app.get("/api/session-guards/{thread_id}/live-status")
    def live_guard_status(thread_id: UUID):
        return guards.live_status(str(thread_id))

    @app.get("/api/session-guards")
    def list_guards():
        return guards.list()

    @app.post("/api/session-guards", status_code=201)
    def enroll_guard(data: GuardInput):
        return guards.enroll(str(data.thread_id), data.resume_on_quota)

    @app.post("/api/session-guards/{thread_id}/start-turn")
    def start_guard_turn(thread_id: UUID, data: GuardStart):
        return guards.control(str(thread_id), prompt=data.prompt, turn_id=data.previous_turn_id,
                              resume_on_quota=data.resume_on_quota)

    @app.post("/api/session-guards/{thread_id}/interrupt-turn")
    def interrupt_guard_turn(thread_id: UUID, data: GuardInterrupt):
        return guards.control(str(thread_id), turn_id=data.turn_id)

    @app.post("/api/session-guards/{thread_id}/stop")
    def stop_guard(thread_id: UUID):
        return {"stopped": True, "guard": guards.stop(str(thread_id))}

    @app.post("/api/session-guards/{thread_id}/reconcile")
    def reconcile_guard(thread_id: UUID):
        return {"checked": True, "guard": guards.reconcile(str(thread_id))}

    @app.post("/api/jobs", status_code=201)
    def create_job(job: JobInput, start: bool = False):
        if job.codex_project_id:
            validate_project(codex, job.codex_project_id, job.cwd)
        result = store.create(job, time.time(), start=start)
        scheduler.notify()
        return result

    @app.get("/api/jobs/{job_id}/events")
    def job_events(job_id: str, limit: int = Query(default=40, ge=1, le=200)):
        return store.events(job_id, limit)

    @app.patch("/api/jobs/{job_id}/schedule")
    def schedule(job_id: str, data: Schedule):
        result = store.edit_schedule(job_id, data, time.time())
        scheduler.notify()
        return result

    @app.post("/api/jobs/{job_id}/actions/{action}")
    def action(job_id: str, action: Literal["start", "pause", "enable"], data: JobAction | None = None):
        retry = str(data.retry_interrupted_turn) if data and data.retry_interrupted_turn else None
        result = store.action(job_id, action, time.time(), retry_interrupted_turn=retry)
        scheduler.notify()
        return result

    if (web_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def page():
        index = web_dir / "index.html"
        if not index.is_file():
            return JSONResponse({"detail": "请先按操作手册构建网页"}, status_code=503)
        return FileResponse(index, headers={"cache-control": "no-cache"})

    return app
