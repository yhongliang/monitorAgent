"""HTTP routes for the orchestration workspace."""

import time

from fastapi import APIRouter, Query
from fastapi.responses import PlainTextResponse

from dashboard import planner
from dashboard.plan_runs import Acceptance, DocumentDecision, PlanRuns, Submission
from dashboard.plans import (DraftInput, PlanError, PlanRequest, Plans, ProjectInput,
                             discover_threads, document_path, list_documents, local_directory,
                             read_document, validate_proposal)
from dashboard.project_catalog import validate_project


def orchestration_router(store, codex, notify, thread_reader=None):
    router = APIRouter(prefix="/api/orchestration")
    plans = Plans(store)
    plan_runs = PlanRuns(store, codex)
    read_threads = thread_reader or discover_threads

    @router.get("/projects")
    def projects():
        return plans.projects()

    @router.post("/projects", status_code=201)
    def register(data: ProjectInput):
        return plans.register(data.cwd)

    @router.post("/discover")
    def discover():
        plans.record_discovery(read_threads(codex), time.time())
        return plans.projects()

    @router.get("/projects/{project_id}/documents")
    def documents(project_id: str):
        return list_documents(local_directory(plans.project(project_id)["cwd"]))

    @router.get("/projects/{project_id}/document")
    def document(project_id: str, path: str = Query(min_length=1, max_length=1024)):
        return read_document(local_directory(plans.project(project_id)["cwd"]), path)

    @router.get("/projects/{project_id}/drafts")
    def drafts(project_id: str):
        return plans.drafts(project_id)

    @router.post("/projects/{project_id}/drafts", status_code=201)
    def create(project_id: str, draft: DraftInput):
        return plans.save(project_id, draft, time.time())

    @router.put("/projects/{project_id}/drafts/{draft_id}")
    def save(project_id: str, draft_id: str, draft: DraftInput):
        return plans.save(project_id, draft, time.time(), draft_id)

    @router.get("/projects/{project_id}/drafts/{draft_id}/documents")
    def versions(project_id: str, draft_id: str):
        return plans.document_versions(project_id, draft_id)

    @router.get("/projects/{project_id}/drafts/{draft_id}/runs")
    def runs(project_id: str, draft_id: str):
        return plan_runs.list(project_id, draft_id)

    @router.post("/projects/{project_id}/drafts/{draft_id}/runs")
    def submit(project_id: str, draft_id: str, data: Submission):
        if data.codex_project_id:
            validate_project(codex, data.codex_project_id, plans.project(project_id)["cwd"])
        result = plan_runs.submit(project_id, draft_id, data.version, time.time(), codex_project_id=data.codex_project_id)
        notify()
        return result

    @router.post("/projects/{project_id}/runs/{run_id}/items/{item_id}/acceptance")
    def accept(project_id: str, run_id: str, item_id: str, data: Acceptance):
        result = plan_runs.accept(project_id, run_id, item_id, data, time.time())
        notify()
        return result

    @router.get("/projects/{project_id}/runs/{run_id}/items/{item_id}/report", response_class=PlainTextResponse)
    def report(project_id: str, run_id: str, item_id: str):
        return plan_runs.report(project_id, run_id, item_id)

    @router.post("/projects/{project_id}/runs/{run_id}/items/{item_id}/documents")
    def resume_documents(project_id: str, run_id: str, item_id: str, data: DocumentDecision):
        result = plan_runs.resume_documents(project_id, run_id, item_id, data.use_frozen, time.time())
        notify()
        return result

    @router.post("/projects/{project_id}/runs/{run_id}/items/{item_id}/observe")
    def observe(project_id: str, run_id: str, item_id: str):
        return plan_runs.observe(project_id, run_id, item_id)

    @router.get("/planner")
    def planner_status():
        config, issue = planner.configuration(store.directory)
        return {"available": bool(config), "issue": issue}

    @router.post("/projects/{project_id}/generate")
    def generate(project_id: str, data: PlanRequest):
        if not data.request:
            raise PlanError("请输入本轮任务要求")
        config, issue = planner.configuration(store.directory)
        if config is None:
            raise PlanError(issue, 503)
        root, threads, docs = plans.context(project_id, data)
        proposal = planner.generate(config, data, root, threads, docs)
        try:
            validate_proposal(proposal, threads, {doc["id"] for doc in docs})
            if proposal.new_document:
                document_path(root, proposal.new_document.path)
        except PlanError as error:
            raise PlanError(f"编排模型返回的草稿未通过校验 · {error}", 502) from error
        return proposal

    return router
