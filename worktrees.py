"""Validated parallel task graphs and Git operations confined to new worktrees."""
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PureWindowsPath
import subprocess
from typing import Literal

from pydantic import Field, model_validator

from dashboard.models import Input
from dashboard.plans import PlanItem
import relay


class Task(PlanItem):
    mode: Literal["execute"] = "execute"
    thread_id: None = None
    document_ids: list[str] = Field(default_factory=list, max_length=0)
    requirement: str = Field(min_length=1, max_length=6000)
    acceptance: str = Field(min_length=1, max_length=4000)
    files: list[str] = Field(min_length=1, max_length=100)
    antigravity: bool = Field(default=False, strict=True)
    routing_type: Literal["off", "development", "docs", "tests", "review"] = "off"

    def prompt(self):
        return (self.requirement + "\n验收条件\n" + self.acceptance +
                "\n只修改以下文件，不提交、不推送、不切换分支，不修改其他工作区。\n" + "\n".join(self.files))

    @model_validator(mode="after")
    def validate_task(self):
        if not self.checks:
            raise ValueError("并行任务必须配置验收命令")
        if len(self.prompt()) > (12000 if self.antigravity else 32000):
            raise ValueError("任务要求、验收条件与文件清单合计过长")
        if self.routing_type != "off" and not self.antigravity:
            raise ValueError("按类型分配需要开启接力")
        for name in self.files:
            if (PureWindowsPath(name).anchor or "\\" in name or ":" in name or "\0" in name
                    or any(part.lower() in ("", ".", "..", ".git") for part in name.split("/"))):
                raise ValueError("请用仓库相对路径逐个指定允许提交的文件")
        return self


class Batch(Input):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    cwd: str = Field(min_length=1)
    workers: int = Field(default=2, ge=1, le=8, strict=True)
    tasks: list[Task] = Field(min_length=1, max_length=30)

    def graph(self):
        ids = {task.id for task in self.tasks}
        if len(ids) != len(self.tasks):
            raise ValueError("任务标识不能重复")
        for task in self.tasks:
            deps = set(task.depends_on)
            if deps - ids or task.id in deps or len(deps) != len(task.depends_on):
                raise ValueError(f"{task.id} 的依赖缺失、重复或指向自身")
        graph = TopologicalSorter({task.id: task.depends_on for task in self.tasks})
        try:
            graph.prepare()
        except CycleError as exc:
            raise ValueError("任务依赖存在环") from exc
        return graph


def git(cwd, *args):
    try:
        result = subprocess.run(["git", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=120, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Git {args[0]} 超时，请核对现场") from exc
    if result.returncode:
        raise ValueError(f"Git {args[0]} 失败，请检查 {cwd} 的 Git 状态")
    return result.stdout.rstrip("\r\n")


def baseline(root, prefix):
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root or git(root, "status", "--porcelain"):
        raise ValueError("批次需要干净的 Git 仓库根目录")
    if git(root, "for-each-ref", "--format=%(refname)", "refs/heads/" + prefix):
        raise ValueError("批次分支已存在，请核对原现场")
    git(root, "var", "GIT_AUTHOR_IDENT")
    git(root, "var", "GIT_COMMITTER_IDENT")
    return git(root, "rev-parse", "--verify", "HEAD")


def create(root, row):
    git(root, "worktree", "add", "-b", row["branch"], row["path"], row["base"])
    verify(row, row["base"], clean=True)


def verify(row, expected, *, clean=False):
    path = Path(row["path"])
    if (Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path
            or git(path, "symbolic-ref", "--short", "HEAD") != row["branch"]
            or git(path, "rev-parse", "HEAD") != expected):
        raise ValueError(f"{path} 的分支或 HEAD 变化，请人工核对")
    if clean and git(path, "status", "--porcelain"):
        raise ValueError(f"{path} 出现未预期的变更，请人工核对")


def check_files(path, task):
    names = {name.decode("utf-8") for name in relay.changed_paths(path)}
    if names - set(task.files):
        raise ValueError(f"{task.id} 修改了清单外文件，停止提交")
    return names


def snapshot(row, task):
    path = row["path"]
    verify(row, row["base"])
    names = check_files(path, task)
    if not names:
        verify(row, row["base"], clean=True)
        return row["base"]
    # Already staged deletions have no matching worktree or index entry.
    removed = git(path, "diff", "--cached", "--no-renames", "--diff-filter=D", "--name-only", "-z")
    pending = names - {name for name in removed.split("\0") if name and not (Path(path) / name).exists()}
    if pending:
        git(path, "--literal-pathspecs", "add", "-A", "--", *sorted(pending))
    staged = set(git(path, "diff", "--cached", "--no-renames", "--name-only", "-z").rstrip("\0").split("\0"))
    if staged != names:
        raise ValueError("暂存内容与已检查文件不一致")
    verify(row, row["base"])
    git(path, "commit", "-m", f"feat: 完成并行任务 {task.id}")
    head = git(path, "rev-parse", "HEAD")
    verify(row, head, clean=True)
    return head


class MergeConflict(ValueError):
    pass


def merge(target, row, task):
    verify(target, target["head"], clean=True)
    verify(row, row["commit"], clean=True)
    if row["commit"] == row["base"]:
        return target["head"]
    path = target["path"]
    try:
        git(path, "-c", "rerere.enabled=false", "merge", "--no-ff", "--no-edit",
            "-m", f"merge: 集成并行任务 {task.id}", row["commit"])
    except ValueError as exc:
        if git(path, "ls-files", "--unmerged"):
            raise MergeConflict(f"任务 {task.id} 合并冲突，已保留分支、索引和工作区，请人工处理 {path}") from exc
        raise
    head = git(path, "rev-parse", "HEAD")
    verify(target, head, clean=True)
    return head
