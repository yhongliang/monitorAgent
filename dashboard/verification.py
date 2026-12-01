"""Run the operator's stage checks and save the result in the selected project."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time

from dashboard.plans import PlanError, document_path, local_directory


CHECK_TIMEOUT = 180
CHECK_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "HOME", "USERPROFILE", "APPDATA",
             "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "COMSPEC"}


def executable_path(name, cwd):
    if name == "python":
        return Path(sys.executable)
    if "/" in name or "\\" in name:
        program = (cwd / name).resolve()
    else:
        located = shutil.which(name)
        if located is None:
            raise OSError("找不到检查程序")
        program = Path(located).resolve()
    if not program.is_file() or (os.name == "nt" and program.suffix.lower() != ".exe"):
        raise OSError("请选择可直接运行的程序（Windows 使用 .exe）")
    return program


def run_check(argv, cwd, control):
    if control.is_stopping():
        return {"argv": argv, "status": "stopped"}
    env = {key: value for key, value in os.environ.items() if key.upper() in CHECK_ENV}
    try:
        with subprocess.Popen([str(executable_path(argv[0], cwd)), *argv[1:]], cwd=cwd, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            deadline = time.monotonic() + CHECK_TIMEOUT
            while child.poll() is None:
                stopped = control.is_stopping()
                if stopped or time.monotonic() >= deadline:
                    child.kill()
                    child.wait()
                    return {"argv": argv, "status": "stopped" if stopped else "timeout"}
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    continue
            return {"argv": argv, "status": "passed" if child.returncode == 0 else "failed",
                    "exit_code": child.returncode}
    except (OSError, ValueError, RuntimeError):
        return {"argv": argv, "status": "unavailable"}


def write_report(root, relative, content):
    target, _ = document_path(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target, _ = document_path(root, relative)
    staged = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".acceptance-", delete=False, mode="w",
                                encoding="utf-8", newline="\n") as output:
            staged = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.link(staged, target)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def verify_stage(store, job_id, cwd, control):
    with store.connect() as con:
        row = con.execute("SELECT run_id,payload FROM plan_run_items WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        return None
    stage = json.loads(row["payload"])
    if not stage.get("record_acceptance"):
        return None
    root = Path(cwd)
    try:
        if local_directory(cwd) != root:
            raise PlanError("项目目录已变更")
        checks = [run_check(argv, root, control) for argv in stage.get("checks", [])]
        failed = [check for check in checks if check["status"] in ("failed", "timeout", "unavailable")]
        if failed:
            result, summary = "failed", f"{len(failed)} 项自动检查失败、超时或无法运行，等待复核"
        elif checks and all(check["status"] == "passed" for check in checks):
            result, summary = "passed", f"{len(checks)} 项自动检查全部通过"
        else:
            result, summary = "manual", "自动检查未配置或已暂停，等待人工复核"
        relative = f"docs/acceptance/{row['run_id']}/{job_id}.md"
        checks_markdown = []
        dispositions = {"passed": "通过", "failed": "失败", "timeout": "超时", "unavailable": "无法运行", "stopped": "暂停"}
        for check in checks:
            command = json.dumps(check["argv"], ensure_ascii=False).replace("`", "\\u0060")
            details = f"，退出码 {check['exit_code']}" if "exit_code" in check else ""
            checks_markdown.append(f"- `{command}` · {dispositions[check['status']]}{details}")
        references = [f"- {doc['path']}，第 {doc['first_line']}–{doc['last_line']} 行（SHA-256 `{doc['sha256']}`）"
                      for doc in stage["documents"]]
        checklist = ["- [ ] " + line.strip().removeprefix("- ") for line in stage["acceptance"].splitlines() if line.strip()]
        checklist.append("- [ ] 复现自动检查并补充需要人工确认的项目。")
        sections = [f"# {stage['title'].replace(chr(10), ' ')}", "## 阶段验收标准\n\n" + stage["acceptance"],
                    "## 自动检查结果\n\n" + summary + "\n\n" + "\n".join(checks_markdown),
                    "## 手动复核\n\n" + "\n".join(checklist)]
        if references:
            sections.append("## 需求来源\n\n" + "\n".join(references))
        write_report(root, relative, "\n\n".join(sections) + "\n")
    except (PlanError, OSError, ValueError, RuntimeError):
        return {"result": "error", "evidence": "无法在项目内创建验收文档，请检查项目路径和写入权限",
                "report_path": None}
    return {"result": result, "evidence": summary, "report_path": relative}
