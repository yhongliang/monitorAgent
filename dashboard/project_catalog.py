"""Registered Codex Desktop projects and their locally controllable chats."""

import json
import os
from pathlib import Path

from app_server import AppServer, ServerError
from dashboard.plans import PlanError, local_directory


def records(server, method, params):
    seen = set()
    while True:
        page = server.call(method, params)
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return
        if cursor in seen:
            raise PlanError("Codex 返回了重复的项目或会话分页游标", 502)
        seen.add(cursor)
        params = params | {"cursor": cursor}


def desktop_memberships():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    try:
        data = json.loads((home / ".codex-global-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, set()
    if not isinstance(data, dict):
        return {}, {}, set()
    assignments = data.get("thread-project-assignments")
    aliases_by_host = data.get("app-server-project-id-by-legacy-project-id-by-host")
    aliases = aliases_by_host.get(f"local:{home}") if isinstance(aliases_by_host, dict) else None
    projectless = data.get("projectless-thread-ids")
    return (assignments if isinstance(assignments, dict) else {}, aliases if isinstance(aliases, dict) else {},
            {item for item in projectless if isinstance(item, str)} if isinstance(projectless, list) else set())


def registered_projects(server):
    return [{"id": row["id"], "name": row["name"], "roots": [root["path"] for root in row["roots"]]}
            for row in records(server, "project/list", {"limit": 100, "sortKey": "position"})]


def validate_project(codex, project_id, cwd):
    try:
        with AppServer(codex, experimental_api=True) as server:
            project = next((entry for entry in registered_projects(server) if entry["id"] == project_id), None)
    except (OSError, ServerError, KeyError, TypeError, AttributeError) as error:
        raise PlanError("暂时无法核对所选 Codex 项目", 503) from error
    if project is None or not any(Path(cwd).is_relative_to(Path(root).resolve()) for root in project["roots"]):
        raise PlanError("所选 Codex 项目或工作目录已变化，请刷新项目后重试", 409)


def read_catalog(codex):
    try:
        with AppServer(codex, experimental_api=True) as server:
            projects = registered_projects(server)
            if not projects:
                return {"projects": [], "sessions": []}
            threads = list(records(server, "thread/list", {"limit": 100, "archived": False, "currentAccountOnly": True,
                                                            "sourceKinds": ["cli", "vscode", "exec", "appServer"]}))
    except (OSError, ServerError, KeyError, TypeError, AttributeError) as error:
        raise PlanError("无法读取 Codex 桌面项目列表，请检查登录状态及 Codex 版本", 503) from error

    registered = {project["id"] for project in projects}
    roots = [(Path(root).resolve(), project["id"]) for project in projects for root in project["roots"]]
    roots.sort(key=lambda entry: len(entry[0].parts), reverse=True)
    assignments, aliases, projectless = desktop_memberships()
    sessions = []
    for thread in threads:
        thread_id = thread.get("id")
        if not thread_id or thread.get("ephemeral") or not thread.get("cwd"):
            continue
        try:
            cwd = local_directory(thread["cwd"])
        except PlanError:
            continue
        project = thread.get("projectId")
        if not project:
            assignment = assignments.get(thread_id)
            if isinstance(assignment, dict):
                if assignment.get("projectKind") != "local":
                    continue
                project = assignment.get("projectId")
            elif thread_id not in projectless:
                project = next((project_id for root, project_id in roots if cwd.is_relative_to(root)), None)
        project = aliases.get(project, project)
        if project in registered:
            sessions.append({"id": thread_id, "title": thread.get("name") or "未命名会话", "cwd": str(cwd),
                             "project_id": project})
    return {"projects": projects, "sessions": sessions}
