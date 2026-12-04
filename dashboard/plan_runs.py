"""Submit immutable plan versions and track their task acceptance."""

import json
from pathlib import Path
import time
import uuid

from pydantic import Field, ValidationError
from typing import Literal

from app_server import AppServer, ServerError
from dashboard.models import Input, JobInput, Schedule, next_window, utc_iso
from dashboard.plans import PlanError, PlanProposal, document_path, local_directory, read_document, validate_proposal
from dashboard.store import json_text
from monitor import read_thread


class Submission(Input):
    version: int = Field(ge=1)
    codex_project_id: str | None = Field(default=None, min_length=1, max_length=150)


class Acceptance(Input):
    result: Literal['passed', 'failed']
    evidence: str = Field(min_length=1, max_length=4000)


class DocumentDecision(Input):
    use_frozen: bool = False


class DocumentConflict(Exception):
    def __init__(self, issues):
        self.issues = issues
        super().__init__("需求文档已变更或无法读取，派发已暂停")


def verify_documents(store, job_id, cwd):
    with store.connect() as con:
        row = con.execute("SELECT payload,frozen FROM plan_run_items WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        return
    root = Path(cwd)
    try:
        unchanged = local_directory(cwd) == root
    except PlanError:
        unchanged = False
    if not unchanged:
        raise DocumentConflict([{"path": ".", "reason": "unsafe"}])
    issues = []
    for doc in json.loads(row["payload"])["documents"]:
        path = doc["path"]
        try:
            document_path(root, path)
        except PlanError:
            issues.append({"path": path, "reason": "unsafe"})
            continue
        if row["frozen"]:
            continue
        try:
            if read_document(root, path)["sha256"] != doc["sha256"]:
                issues.append({"path": path, "reason": "changed"})
        except PlanError:
            issues.append({"path": path, "reason": "unavailable"})
    if issues:
        raise DocumentConflict(issues)


def execution_job(root, item, documents, schedule, continuous, codex_project_id=None):
    sections = [item.requirement, "验收条件\n" + item.acceptance,
                "请按验收条件实际验证。报告执行过的检查、结果、人工复核步骤与未验证项。"]
    if documents:
        sections.append("需求参考片段\n以下内容用于核对任务要求。\n" + "\n\n".join(
            f"{doc['path']}（{doc['first_line']}–{doc['last_line']} 行）\n{doc['excerpt']}" for doc in documents
        ))
    try:
        return JobInput(title=item.title, cwd=str(root), prompt="\n\n".join(sections), codex_project_id=codex_project_id,
                        max_resumes=item.max_resumes, resume_until_complete=continuous, schedule=schedule)
    except ValidationError as error:
        raise PlanError(f"任务「{item.title}」的执行要求无效或超过长度限制") from error


def read_observation(codex, thread_id, cwd):
    try:
        with AppServer(codex) as server:
            thread, turn = read_thread(server, thread_id)
        if thread.get("id") != thread_id or local_directory(thread.get("cwd") or "") != Path(cwd):
            raise PlanError("会话目录与计划项目不匹配", 409)
        return {"status": thread["status"]["type"], "turn_id": turn.get("id"), "turn_status": turn.get("status")}
    except (OSError, ServerError, KeyError, TypeError) as error:
        raise PlanError("无法读取已有会话的快照", 503) from error


class PlanRuns:
    def __init__(self, store, codex):
        self.store = store
        self.codex = codex

    @staticmethod
    def _draft(con, project_id, draft_id):
        row = con.execute("""SELECT d.version,d.payload,p.cwd,p.threads FROM plan_drafts d
                             JOIN projects p ON p.id=d.project_id WHERE d.id=? AND d.project_id=?""",
                          (draft_id, project_id)).fetchone()
        if row is None:
            raise PlanError("计划草稿不存在", 404)
        return row

    @staticmethod
    def _run(con, run_id):
        row = con.execute("SELECT * FROM plan_runs WHERE id=?", (run_id,)).fetchone()
        rows = con.execute("""SELECT i.*,j.monitor_state,j.codex_state,j.thread_id,j.next_start_at,j.next_check_at,j.schedule,
                              v.result AS verification_result,v.report_path,v.evidence AS verification_evidence
                              FROM plan_run_items i LEFT JOIN jobs j ON j.id=i.job_id
                              LEFT JOIN plan_verifications v ON v.job_id=i.job_id
                              WHERE i.run_id=? ORDER BY i.ordinal""", (run_id,)).fetchall()
        items = []
        by_id = {}
        for entry in rows:
            payload = json.loads(entry["payload"])
            blockers = [ref for ref in payload["depends_on"] if by_id[ref]["acceptance_result"] != "passed"]
            item = {key: entry[key] for key in ("item_id", "job_id", "monitor_state", "codex_state",
                                                "acceptance_result", "acceptance_evidence", "verification_result",
                                                "report_path", "verification_evidence")}
            item.update(title=payload["title"], mode=payload["mode"], acceptance=payload["acceptance"],
                        thread_id=entry["thread_id"] or payload["thread_id"], blocking_items=blockers,
                        timezone=json.loads(entry["schedule"])["timezone"] if entry["schedule"] else None,
                        next_start_at=utc_iso(entry["next_start_at"]), next_check_at=utc_iso(entry["next_check_at"]),
                        observation=json.loads(entry["observation"]) if entry["observation"] else None,
                        document_issues=json.loads(entry["document_issues"]) if entry["document_issues"] else [])
            items.append(item)
            by_id[entry["item_id"]] = item
        return {"id": run_id, "version": row["version"], "created_at": utc_iso(row["created_at"]), "items": items}

    def list(self, project_id, draft_id):
        with self.store.connect() as con:
            self._draft(con, project_id, draft_id)
            rows = con.execute("SELECT id FROM plan_runs WHERE draft_id=? ORDER BY version DESC", (draft_id,))
            return [self._run(con, row["id"]) for row in rows]

    def submit(self, project_id, draft_id, version, now, *, codex_project_id=None):
        with self.store.connect(write=True) as con:
            draft = self._draft(con, project_id, draft_id)
            existing = con.execute("SELECT id FROM plan_runs WHERE draft_id=? AND version=?",
                                   (draft_id, version)).fetchone()
            if existing:
                return self._run(con, existing["id"])
            if draft["version"] != version:
                raise PlanError("草稿已更新，请重新打开并确认当前版本", 409)
            payload = json.loads(draft["payload"])
            proposal = PlanProposal.model_validate({key: payload[key] for key in PlanProposal.model_fields if key in payload})
            docs = {doc["id"]: doc for doc in payload["documents"]}
            validate_proposal(proposal, {item["id"] for item in json.loads(draft["threads"])}, docs)
            if not any(item.mode != "exclude" for item in proposal.items):
                raise PlanError("计划需要至少一项执行或仅监测任务")
            if any(item.mode == "execute" and item.thread_id for item in proposal.items):
                raise PlanError("本阶段的执行项需要选择新建会话。已有会话可提交为仅监测项")
            root = local_directory(draft["cwd"])
            if root != Path(draft["cwd"]):
                raise PlanError("项目目录已变化，请重新选择项目", 409)
            window = next_window(proposal.schedule, now)
            if window and window[1] <= now and any(item.mode == "execute" for item in proposal.items):
                raise PlanError("计划预约窗口已结束，请更新草稿排期", 409)
            run_id = str(uuid.uuid4())
            con.execute("INSERT INTO plan_runs VALUES(?,?,?,?)", (run_id, draft_id, version, now))
            jobs = {}
            for ordinal, item in enumerate(proposal.items):
                if item.mode == "exclude":
                    continue
                documents = [docs[ref] for ref in dict.fromkeys(item.document_ids)]
                job_id = None
                if item.mode == "execute":
                    job = execution_job(root, item, documents, proposal.schedule, proposal.continuous, codex_project_id)
                    job_id = self.store._insert_job(con, job, now, start=True)
                    jobs[item.id] = job_id
                    self.store._event(con, job_id, now, "plan_submitted", "操作者已提交计划任务",
                                      {"draft_id": draft_id, "version": version, "run_id": run_id, "item_id": item.id})
                snapshot = item.model_dump() | {"documents": documents,
                                                "record_acceptance": proposal.continuous or bool(item.checks)}
                con.execute("""INSERT INTO plan_run_items(run_id,item_id,ordinal,payload,job_id) VALUES(?,?,?,?,?)""",
                            (run_id, item.id, ordinal, json_text(snapshot), job_id))
                con.executemany("INSERT INTO plan_run_dependencies VALUES(?,?,?)",
                                [(run_id, item.id, jobs[ref]) for ref in dict.fromkeys(item.depends_on)])
            return self._run(con, run_id)

    @staticmethod
    def _item(con, project_id, run_id, item_id):
        row = con.execute("""SELECT i.*,p.cwd FROM plan_run_items i JOIN plan_runs r ON r.id=i.run_id
                             JOIN plan_drafts d ON d.id=r.draft_id JOIN projects p ON p.id=d.project_id
                             WHERE d.project_id=? AND i.run_id=? AND i.item_id=?""",
                          (project_id, run_id, item_id)).fetchone()
        if row is None:
            raise PlanError("计划任务不存在", 404)
        return row

    def accept(self, project_id, run_id, item_id, data, now):
        with self.store.connect(write=True) as con:
            item = self._item(con, project_id, run_id, item_id)
            job_id = item["job_id"]
            if not job_id or self.store._job(con, job_id)["monitor_state"] != "completed":
                raise PlanError("请等待 Codex 任务完成后再记录验收", 409)
            if item["acceptance_result"] == data.result and item["acceptance_evidence"] == data.evidence:
                return self._run(con, run_id)
            if item["acceptance_result"] == "passed":
                raise PlanError("此任务已通过验收，后续任务可能已经开始", 409)
            con.execute("UPDATE plan_run_items SET acceptance_result=?,acceptance_evidence=? WHERE job_id=?",
                        (data.result, data.evidence, job_id))
            message = "操作者已确认验收通过" if data.result == "passed" else "操作者记录验收失败"
            self.store._event(con, job_id, now, "acceptance", message, data.model_dump())
            return self._run(con, run_id)

    def report(self, project_id, run_id, item_id):
        with self.store.connect() as con:
            item = self._item(con, project_id, run_id, item_id)
            row = con.execute("SELECT report_path FROM plan_verifications WHERE job_id=?", (item["job_id"],)).fetchone()
        if not row or not row["report_path"]:
            raise PlanError("验收文档尚未生成", 404)
        root = local_directory(item["cwd"])
        if root != Path(item["cwd"]):
            raise PlanError("项目目录已变化，请重新选择项目", 409)
        return read_document(root, row["report_path"])["content"]

    def resume_documents(self, project_id, run_id, item_id, use_frozen, now):
        with self.store.connect(write=True) as con:
            item = self._item(con, project_id, run_id, item_id)
            job_id = item["job_id"]
            if not job_id or not item["document_issues"]:
                raise PlanError("该任务当前没有待处理的文档变更", 409)
            if use_frozen and any(issue["reason"] == "unsafe" for issue in json.loads(item["document_issues"])):
                raise PlanError("文档或项目路径需要先恢复，才可继续派发", 409)
            job = self.store._job(con, job_id)
            window = next_window(Schedule.model_validate_json(job["schedule"]), now)
            if window and window[1] <= now:
                raise PlanError("预约窗口已结束，请先在任务详情编辑排期", 409)
            con.execute("UPDATE plan_run_items SET frozen=?,document_issues=NULL WHERE job_id=?", (use_frozen, job_id))
            con.execute("""UPDATE jobs SET monitor_state=?,codex_state='idle',next_start_at=?,queued_at=?,
                           updated_at=? WHERE id=?""",
                        ("scheduled" if window else "queued", window[0] if window else None,
                         None if window else now, now, job_id))
            kind = "document_frozen" if use_frozen else "document_recheck"
            message = "操作者已确认沿用提交时保存的需求片段" if use_frozen else "操作者已请求重新核对需求文档"
            self.store._event(con, job_id, now, kind, message)
            return self._run(con, run_id)

    def observe(self, project_id, run_id, item_id):
        with self.store.connect() as con:
            item = self._item(con, project_id, run_id, item_id)
            payload = json.loads(item["payload"])
            if payload["mode"] != "observe":
                raise PlanError("只有仅监测项支持读取会话快照", 409)
            blocked = con.execute("""SELECT 1 FROM plan_run_dependencies d JOIN plan_run_items i
                                     ON i.job_id=d.prerequisite_job_id WHERE d.run_id=? AND d.item_id=?
                                     AND i.acceptance_result IS NOT 'passed'""", (run_id, item_id)).fetchone()
            if blocked:
                raise PlanError("请等待前置任务通过验收", 409)
        observation = read_observation(self.codex, payload["thread_id"], item["cwd"])
        with self.store.connect(write=True) as con:
            con.execute("UPDATE plan_run_items SET observation=? WHERE run_id=? AND item_id=?",
                        (json_text(observation | {"checked_at": utc_iso(time.time())}), run_id, item_id))
            return self._run(con, run_id)
