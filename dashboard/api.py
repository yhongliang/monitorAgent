"""Same-origin API and static dashboard assets."""

from contextlib import asynccontextmanager
from pathlib import Path
import platform
import time
from typing import Literal

from fastapi import FastAPI, Request, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dashboard.models import JobInput, Schedule, utc_iso
from dashboard.scheduler import Scheduler
from dashboard.store import JobConflict, MissingJob, Store
from monitor import lock_job


WEB = Path(__file__).resolve().parents[1] / "web" / "dist"
HOSTS = ("127.0.0.1", "localhost")


def create_app(data_dir: Path, codex="codex", *, runner=None, quota_reader=None,
               start_scheduler=True, web_dir=WEB):
    store = Store(data_dir)
    scheduler_options = {"quota_reader": quota_reader}
    if runner is not None:
        scheduler_options["runner"] = runner
    scheduler = Scheduler(store, codex, **scheduler_options)

    @asynccontextmanager
    async def lifespan(_app):
        with lock_job(data_dir / "dashboard.lock"):
            store.initialize()
            if start_scheduler:
                scheduler.open()
            try:
                yield
            finally:
                if start_scheduler:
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

    @app.get("/api/overview")
    def overview():
        return {"host": platform.node() or "本机", "checked_at": utc_iso(time.time()),
                "quota": store.quota()}

    @app.get("/api/jobs")
    def jobs():
        return store.list_jobs()

    @app.post("/api/jobs", status_code=201)
    def create_job(job: JobInput):
        result = store.create(job, time.time())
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
    def action(job_id: str, action: Literal["start", "pause", "enable"]):
        result = store.action(job_id, action, time.time())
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
