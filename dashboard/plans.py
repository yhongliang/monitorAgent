"""Local project discovery, document snapshots and versioned orchestration drafts."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
import uuid

from pydantic import Field, StringConstraints, model_validator

from app_server import AppServer, ServerError
from dashboard.models import Input, Schedule, next_window, utc_iso
from dashboard.store import json_text


DOCUMENT_EXTENSIONS = {".md", ".markdown", ".txt", ".rst", ".adoc"}
MAX_DOCUMENT_BYTES = 256_000
MAX_EXCERPT = 12_000


class PlanError(ValueError):
    def __init__(self, message, status=422):
        self.status = status
        super().__init__(message)


class ProjectInput(Input):
    cwd: str = Field(min_length=1, max_length=4096)


class DocumentSelection(Input):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    path: str = Field(min_length=1, max_length=1024)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)


class PlanRequest(Input):
    request: str = Field(default="", max_length=12_000)
    thread_id: str | None = Field(default=None, min_length=1, max_length=150)
    documents: list[DocumentSelection] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def unique_documents(self):
        if len({doc.id for doc in self.documents}) != len(self.documents):
            raise ValueError("需求片段标识不能重复")
        return self


class PlanItem(Input):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    title: str = Field(min_length=1, max_length=100)
    requirement: str = Field(default="", max_length=6000)
    mode: Literal["exclude", "observe", "execute"] = "exclude"
    thread_id: str | None = Field(default=None, min_length=1, max_length=150)
    acceptance: str = Field(default="", max_length=4000)
    max_resumes: int = Field(default=0, ge=0, le=30)
    depends_on: list[str] = Field(default_factory=list, max_length=30)
    document_ids: list[str] = Field(default_factory=list, max_length=10)
    checks: list[Annotated[list[Annotated[str, StringConstraints(strip_whitespace=False, max_length=1024)]],
                           Field(min_length=1, max_length=24)]] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def validate_checks(self):
        if any(not argv[0].strip() or any("\0" in part for part in argv) for argv in self.checks):
            raise ValueError("验收检查需要有效的程序名和参数")
        return self


class NewDocument(Input):
    path: str = Field(min_length=1, max_length=1024)
    content: Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=24_000)]


class PlanProposal(Input):
    schedule: Schedule = Field(default_factory=Schedule)
    items: list[PlanItem] = Field(default_factory=list, max_length=30)
    new_document: NewDocument | None = None
    continuous: bool = False


class DraftInput(PlanRequest, PlanProposal):
    version: int = Field(default=0, ge=0)


def local_directory(value):
    try:
        path = Path(value).expanduser()
        if path.is_absolute() and path.is_dir():
            return path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        pass
    raise PlanError("请输入本机可访问的绝对项目目录")


def document_path(root, relative):
    path = Path(relative.replace("\\", "/"))
    if (path.is_absolute() or PureWindowsPath(relative).anchor or not path.parts
            or any(part.startswith(".") or ":" in part for part in path.parts)
            or path.suffix.lower() not in DOCUMENT_EXTENSIONS):
        raise PlanError("请选择项目内的文本需求文档")
    try:
        target = (root / path).resolve()
        within = target.relative_to(root)
    except (ValueError, OSError, RuntimeError) as error:
        raise PlanError("文档路径必须位于项目目录内") from error
    if any(part.startswith(".") for part in within.parts) or target.suffix.lower() not in DOCUMENT_EXTENSIONS:
        raise PlanError("请选择项目内的文本需求文档")
    return target, path.as_posix()


def read_document(root, relative):
    target, path = document_path(root, relative)
    try:
        if not target.is_file():
            raise PlanError("需求文档不存在", 404)
        with target.open("rb") as source:
            raw = source.read(MAX_DOCUMENT_BYTES + 1)
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise PlanError("需求文档超过 256 KB")
        content = raw.decode("utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise PlanError("无法读取 UTF-8 格式的需求文档") from error
    return {"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "content": content,
            "line_count": len(content.splitlines())}


def list_documents(root):
    found = []
    skipped = {"node_modules", "dist", "build", "venv", "__pycache__"}
    for index, (folder, dirs, files) in enumerate(os.walk(root)):
        if index >= 300 or len(found) >= 200:
            break
        directory = Path(folder)
        keep = []
        for name in sorted(dirs):
            if name.startswith(".") or name.lower() in skipped:
                continue
            try:
                if (directory / name).resolve() == directory / name:
                    keep.append(name)
            except (OSError, RuntimeError):
                continue
        dirs[:] = keep
        for name in sorted(files):
            if len(found) >= 200:
                break
            path = (directory / name).relative_to(root)
            if name.startswith(".") or path.suffix.lower() not in DOCUMENT_EXTENSIONS:
                continue
            try:
                document_path(root, path.as_posix())
            except PlanError:
                continue
            found.append(path.as_posix())
    return sorted(found)


def discover_threads(codex):
    grouped = {}
    cursors = set()
    params = {"limit": 100, "archived": False, "currentAccountOnly": True,
              "sourceKinds": ["cli", "vscode", "exec", "appServer"]}
    try:
        with AppServer(codex) as server:
            while True:
                page = server.call("thread/list", params)
                for thread in page["data"]:
                    if not thread.get("cwd") or not thread.get("id"):
                        continue
                    try:
                        cwd = local_directory(thread["cwd"])
                    except PlanError:
                        continue
                    status = (thread.get("status") or {}).get("type", "unknown")
                    grouped.setdefault(cwd, {})[thread["id"]] = {
                        "id": thread["id"], "name": thread.get("name") or "未命名会话",
                        "status": status, "branch": (thread.get("gitInfo") or {}).get("branch"),
                        "updated_at": thread.get("updatedAt"),
                    }
                cursor = page.get("nextCursor")
                if not cursor:
                    return grouped
                if cursor in cursors:
                    raise PlanError("Codex 返回了重复的会话分页游标", 502)
                cursors.add(cursor)
                params = params | {"cursor": cursor}
    except (OSError, ServerError, KeyError, TypeError, AttributeError) as error:
        raise PlanError("无法读取 Codex 会话。请检查本机 Codex CLI 和登录状态", 503) from error


def validate_proposal(proposal, thread_ids, document_ids):
    seen = {}
    for item in proposal.items:
        if item.id in seen:
            raise PlanError("任务标识不能重复")
        if item.thread_id and item.thread_id not in thread_ids:
            raise PlanError("任务引用了其他项目或不可见的会话")
        if item.mode == "observe" and not item.thread_id:
            raise PlanError("仅监测任务需要选择已有会话")
        if item.mode == "execute" and (not item.requirement or not item.acceptance):
            raise PlanError("执行项需要填写任务要求和验收条件")
        if any(ref not in document_ids for ref in item.document_ids):
            raise PlanError("任务引用了计划中不存在的文档片段")
        if any(seen.get(ref) != "execute" for ref in item.depends_on):
            raise PlanError("前置任务必须是排在该项之前的执行项")
        seen[item.id] = item.mode


class Plans:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def public_project(row):
        cwd = Path(row["cwd"])
        return {"id": row["id"], "cwd": str(cwd), "name": cwd.name or str(cwd),
                "threads": json.loads(row["threads"]), "threads_checked_at": utc_iso(row["threads_checked_at"])}

    def projects(self):
        with self.store.connect() as con:
            return [self.public_project(row) for row in con.execute("SELECT * FROM projects ORDER BY path_key")]

    def project(self, project_id):
        with self.store.connect() as con:
            row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise PlanError("项目不存在", 404)
        return self.public_project(row)

    @staticmethod
    def _register(con, cwd):
        key = os.path.normcase(str(cwd))
        con.execute("INSERT OR IGNORE INTO projects(id,cwd,path_key) VALUES(?,?,?)",
                    (str(uuid.uuid4()), str(cwd), key))
        return con.execute("SELECT * FROM projects WHERE path_key=?", (key,)).fetchone()

    def register(self, cwd):
        with self.store.connect(write=True) as con:
            return self.public_project(self._register(con, local_directory(cwd)))

    def record_discovery(self, grouped, now):
        with self.store.connect(write=True) as con:
            con.execute("UPDATE projects SET threads='[]',threads_checked_at=?", (now,))
            for cwd, threads in grouped.items():
                project = self._register(con, cwd)
                con.execute("UPDATE projects SET threads=?,threads_checked_at=? WHERE id=?",
                            (json_text(list(threads.values())), now, project["id"]))

    def context(self, project_id, request, previous=()):
        project = self.project(project_id)
        root = local_directory(project["cwd"])
        threads = {thread["id"]: thread for thread in project["threads"]}
        if request.thread_id and request.thread_id not in threads:
            raise PlanError("所选会话不在当前项目的可见会话中")
        saved = {doc["id"]: doc for doc in previous}
        documents = []
        for selection in request.documents:
            fields = selection.model_dump()
            old = saved.get(selection.id)
            if old and all(old[key] == value for key, value in fields.items()):
                documents.append(old)
                continue
            doc = read_document(root, selection.path)
            if doc["sha256"] != selection.sha256:
                raise PlanError("需求文档已变更，请重新读取并选择片段", 409)
            if not selection.first_line <= selection.last_line <= doc["line_count"]:
                raise PlanError("需求片段的行号范围无效")
            excerpt = "\n".join(doc["content"].splitlines()[selection.first_line - 1:selection.last_line])
            if len(excerpt) > MAX_EXCERPT:
                raise PlanError("需求片段超过 12000 字符，请缩小选择范围")
            documents.append(fields | {"path": doc["path"], "excerpt": excerpt})
        return root, threads, documents

    def drafts(self, project_id):
        self.project(project_id)
        with self.store.connect() as con:
            rows = con.execute("SELECT * FROM plan_drafts WHERE project_id=? ORDER BY updated_at DESC,id",
                               (project_id,)).fetchall()
        return [self.public_draft(row) for row in rows]

    @staticmethod
    def public_draft(row):
        return json.loads(row["payload"]) | {"id": row["id"], "version": row["version"],
                                             "updated_at": utc_iso(row["updated_at"])}

    def save(self, project_id, draft, now, draft_id=None):
        with self.store.connect(write=True) as con:
            previous = ()
            old_payload = None
            if draft_id is not None:
                old = con.execute("SELECT * FROM plan_drafts WHERE id=? AND project_id=?",
                                  (draft_id, project_id)).fetchone()
                if old is None:
                    raise PlanError("计划草稿不存在", 404)
                if old["version"] != draft.version:
                    raise PlanError("草稿已在其他窗口更新，请重新打开", 409)
                old_payload = json.loads(old["payload"])
                previous = old_payload["documents"]
            elif draft.version != 0:
                raise PlanError("新草稿的版本必须为 0")
            root, threads, documents = self.context(project_id, draft, previous)
            validate_proposal(draft, threads, {doc["id"] for doc in documents})
            if draft.new_document:
                document_path(root, draft.new_document.path)
            payload = draft.model_dump(exclude={"version"}) | {"documents": documents}
            if old_payload is not None and all(old_payload.get(key) == value for key, value in payload.items()):
                return self.public_draft(old)
            window = next_window(draft.schedule, now)
            payload["window"] = {"start": utc_iso(window[0]), "end": utc_iso(window[1])} if window else None
            draft_id = draft_id or str(uuid.uuid4())
            version = draft.version + 1
            con.execute("""INSERT INTO plan_drafts(id,project_id,version,payload,updated_at) VALUES(?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET version=excluded.version,payload=excluded.payload,
                           updated_at=excluded.updated_at""",
                        (draft_id, project_id, version, json_text(payload), now))
        return payload | {"id": draft_id, "version": version, "updated_at": utc_iso(now)}

    def document_versions(self, project_id, draft_id):
        root = local_directory(self.project(project_id)["cwd"])
        with self.store.connect() as con:
            row = con.execute("SELECT payload FROM plan_drafts WHERE id=? AND project_id=?",
                              (draft_id, project_id)).fetchone()
        if row is None:
            raise PlanError("计划草稿不存在", 404)
        versions = {}
        for doc in json.loads(row["payload"])["documents"]:
            try:
                current = read_document(root, doc["path"])
                versions[doc["id"]] = "current" if current["sha256"] == doc["sha256"] else "changed"
            except PlanError:
                versions[doc["id"]] = "unavailable"
        return versions
