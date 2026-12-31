"""Persistent task queue, scheduling transitions and event history."""

from contextlib import contextmanager, closing
import json
from pathlib import Path
import sqlite3
import uuid

from dashboard.models import JobInput, Schedule, next_window, utc_iso


RUNNING = ("monitoring", "pausing")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    cwd TEXT NOT NULL,
    config TEXT NOT NULL,
    schedule TEXT NOT NULL,
    monitor_state TEXT NOT NULL,
    codex_state TEXT NOT NULL DEFAULT 'idle',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_start_at REAL,
    next_check_at REAL,
    window_end_at REAL,
    queued_at REAL,
    thread_id TEXT,
    resumes INTEGER NOT NULL DEFAULT 0,
    reset_count INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(monitor_state, queued_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    occurred_at REAL NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id DESC);
CREATE TABLE IF NOT EXISTS quota (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT,
    fetched_at REAL,
    error TEXT
);
INSERT OR IGNORE INTO quota(id) VALUES (1);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    cwd TEXT NOT NULL,
    path_key TEXT NOT NULL UNIQUE,
    threads TEXT NOT NULL DEFAULT '[]',
    threads_checked_at REAL
);
CREATE TABLE IF NOT EXISTS plan_drafts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS project_drafts ON plan_drafts(project_id,updated_at DESC);
CREATE TABLE IF NOT EXISTS plan_runs (
    id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL REFERENCES plan_drafts(id),
    version INTEGER NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(draft_id,version)
);
CREATE TABLE IF NOT EXISTS plan_run_items (
    run_id TEXT NOT NULL REFERENCES plan_runs(id),
    item_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL,
    job_id TEXT UNIQUE REFERENCES jobs(id),
    acceptance_result TEXT,
    acceptance_evidence TEXT,
    observation TEXT,
    frozen INTEGER NOT NULL DEFAULT 0,
    document_issues TEXT,
    PRIMARY KEY(run_id,item_id)
);
CREATE TABLE IF NOT EXISTS plan_run_dependencies (
    run_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    prerequisite_job_id TEXT NOT NULL REFERENCES plan_run_items(job_id),
    PRIMARY KEY(run_id,item_id,prerequisite_job_id),
    FOREIGN KEY(run_id,item_id) REFERENCES plan_run_items(run_id,item_id)
);
CREATE TABLE IF NOT EXISTS plan_verifications (
    job_id TEXT PRIMARY KEY REFERENCES plan_run_items(job_id),
    result TEXT NOT NULL,
    report_path TEXT,
    evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_guards (
    thread_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    cwd TEXT NOT NULL,
    account TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL,
    next_check_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS session_guards_due ON session_guards(enabled,next_check_at);
"""


class MissingJob(ValueError):
    pass


class JobConflict(ValueError):
    pass


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def public_job(row):
    result = dict(row)
    config = json.loads(result.pop("config"))
    result["schedule"] = json.loads(result["schedule"])
    result["limits"] = {"antigravity": config.get("antigravity", False),
                        "routing_type": config.get("routing_type", "off"),
                        "max_relays": config.get("max_relays", 0),
                        "max_stalled_relays": config.get("max_stalled_relays", 0),
                        "task_minutes": config.get("task_minutes", 0),
                        "max_resumes": config["max_resumes"], "max_auto_resets": 0,
                        "resume_until_complete": config.get("resume_until_complete", False),
                        "reserve_reset_cards": config.get("reserve_reset_cards", 1)}
    result["reviewer_model"] = (config.get("reviewer") or {}).get("model")
    result["codex_project_id"] = config.get("codex_project_id")
    result["source"] = "existing" if config.get("thread_id") else "new"
    for key in ("created_at", "updated_at", "next_start_at", "next_check_at", "window_end_at", "queued_at"):
        result[key] = utc_iso(result[key])
    return result


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "control.sqlite3"

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=8)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(SCHEMA)

    @staticmethod
    def _job(con, job_id):
        row = con.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise MissingJob("未找到该任务")
        return row

    @staticmethod
    def _event(con, job_id, now, kind, message, detail=None):
        con.execute(
            "INSERT INTO events(job_id, occurred_at, kind, message, details) VALUES (?, ?, ?, ?, ?)",
            (job_id, now, kind, message, json_text(detail or {})),
        )

    def list_jobs(self):
        with self.connect() as con:
            return [public_job(row) for row in con.execute("SELECT * FROM jobs ORDER BY created_at DESC, id")]

    def job(self, job_id):
        with self.connect() as con:
            return public_job(self._job(con, job_id))

    def events(self, job_id, limit):
        with self.connect() as con:
            self._job(con, job_id)
            rows = con.execute(
                "SELECT id, occurred_at, kind, message, details FROM events WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            )
            return [dict(row) | {"occurred_at": utc_iso(row["occurred_at"]), "details": json.loads(row["details"])}
                    for row in rows]

    def create(self, data: JobInput, now, *, start=False):
        with self.connect(write=True) as con:
            return public_job(self._job(con, self._insert_job(con, data, now, start=start)))

    def _insert_job(self, con, data, now, *, start=False):
        if data.thread_id and self.guarded(con, data.thread_id):
            raise JobConflict("该 Codex 会话已由会话守护负责监控")
        job_id = str(uuid.uuid4())
        window = next_window(data.schedule, now)
        queued = start and window is None
        con.execute(
            """INSERT INTO jobs(id,title,cwd,config,schedule,monitor_state,created_at,updated_at,
                                next_start_at,thread_id,queued_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, data.title, data.cwd, json_text(data.monitor_config()), json_text(data.schedule.model_dump()),
             "queued" if queued else "scheduled" if window else "draft", now, now,
             window[0] if window else None, data.thread_id, now if queued else None),
        )
        self._event(con, job_id, now, "created", "已创建任务并保存排期" if window else "已创建任务")
        return job_id

    def edit_schedule(self, job_id, schedule: Schedule, now):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = row["monitor_state"]
            if status in (*RUNNING, "queued", "completed"):
                raise JobConflict("请在任务离开执行队列后编辑排期")
            window = next_window(schedule, now)
            if status in ("draft", "scheduled"):
                status = "scheduled" if window else "draft"
            next_start = window[0] if status == "scheduled" else None
            con.execute(
                "UPDATE jobs SET schedule=?,monitor_state=?,next_start_at=?,updated_at=? WHERE id=?",
                (json_text(schedule.model_dump()), status, next_start, now, job_id),
            )
            self._event(con, job_id, now, "schedule", "已更新排期")
            return public_job(self._job(con, job_id))

    def action(self, job_id, action, now, *, retry_interrupted_turn=None):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = row["monitor_state"]
            if action in ("start", "enable") and row["thread_id"] and self.guarded(con, row["thread_id"]):
                raise JobConflict("该 Codex 会话已由会话守护负责监控")
            if status == "completed":
                raise JobConflict("任务已完成。请为下一轮工作创建新任务")
            if action in ("start", "enable") and status in (*RUNNING, "queued"):
                raise JobConflict("该任务已在队列或正在监测")
            detail = None
            if retry_interrupted_turn:
                if action != "start" or status != "attention" or not row["thread_id"]:
                    raise JobConflict("只有待处理的已有回合可请求续跑中断")
                detail = {"retry_interrupted_turn": retry_interrupted_turn}
            linked = con.execute("SELECT document_issues FROM plan_run_items WHERE job_id=?", (job_id,)).fetchone()
            if linked and action in ("start", "enable") and linked["document_issues"] is not None:
                raise JobConflict("请先在对话编排中处理需求文档变更")
            if linked and action == "start" and Schedule.model_validate_json(row["schedule"]).mode != "manual":
                raise JobConflict("请启用已保存的排期，或先改为手动启动")
            queued_at = None
            next_start = None
            window_end = None
            stop_reason = None
            if action == "start":
                status, queued_at = "queued", now
                message = ("操作者已请求续跑指定的中断回合" if detail
                           else "操作者已请求立即监测，任务进入队列")
            elif action == "enable":
                schedule = Schedule.model_validate_json(row["schedule"])
                window = next_window(schedule, now)
                if not window:
                    raise JobConflict("请先设置一次预约或每日窗口")
                if window[1] <= now:
                    raise JobConflict("该预约窗口已结束，请修改排期")
                status, next_start = "scheduled", window[0]
                message = "操作者已重新启用排期"
            else:
                if status in ("paused", "pausing"):
                    return public_job(row)
                status = "pausing" if status == "monitoring" else "paused"
                stop_reason = "manual" if status == "pausing" else None
                message = "已请求暂停，等待当前回合结束" if status == "pausing" else "已暂停监测与排期"
            con.execute(
                """UPDATE jobs SET monitor_state=?,queued_at=?,next_start_at=?,window_end_at=?,
                          next_check_at=NULL,stop_reason=?,updated_at=? WHERE id=?""",
                (status, queued_at, next_start, window_end, stop_reason, now, job_id),
            )
            self._event(con, job_id, now, action, message, detail)
            return public_job(self._job(con, job_id))

    @staticmethod
    def guarded(con, thread_id):
        return con.execute("SELECT 1 FROM session_guards WHERE thread_id=? AND enabled=1", (thread_id,)).fetchone() is not None

    def can_restore_quota_wait(self, row, now):
        config = json.loads(row["config"])
        if (row["monitor_state"] != "monitoring" or row["codex_state"] != "quota"
                or not config.get("resume_until_complete")
                or (row["window_end_at"] is not None and row["window_end_at"] <= now)):
            return False
        state = self.directory / "jobs" / ".monitor-state" / f"{row['id']}.local.json.json"
        try:
            saved = json.loads(state.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Initial handoff may have run before a thread ID was assigned.
            return row["thread_id"] is None and not config.get("antigravity")
        except (OSError, ValueError):
            return False
        return (isinstance(saved, dict) and saved.get("dispatch") is None
                and saved.get("relay_active", False) is False
                and "thread_id" in saved and saved["thread_id"] == row["thread_id"])

    def recover(self, now):
        with self.connect(write=True) as con:
            rows = con.execute("SELECT * FROM jobs WHERE monitor_state IN ('monitoring','pausing')").fetchall()
            for row in rows:
                if self.can_restore_quota_wait(row, now):
                    con.execute("""UPDATE jobs SET monitor_state='queued',queued_at=?,next_check_at=NULL,
                                   updated_at=? WHERE id=?""", (now, now, row["id"]))
                    self._event(con, row["id"], now, "resumed_after_restart", "重启后恢复额度等待，将重新读取官方额度")
                    continue
                con.execute(
                    """UPDATE jobs SET monitor_state='attention',codex_state='unknown',next_check_at=NULL,
                              window_end_at=NULL,stop_reason=NULL,updated_at=? WHERE id=?""",
                    (now, row["id"]),
                )
                self._event(con, row["id"], now, "interrupted", "服务重启。请先核对 Codex 会话后再恢复")

    def advance(self, now):
        with self.connect(write=True) as con:
            rows = con.execute(
                """SELECT * FROM jobs WHERE
                       (monitor_state='scheduled' AND next_start_at <= ?) OR
                       (monitor_state IN ('queued','monitoring') AND window_end_at <= ?)""",
                (now, now),
            ).fetchall()
            for row in rows:
                self._advance_job(con, row, now)

    def _advance_job(self, con, row, now):
        job_id = row["id"]
        schedule = Schedule.model_validate_json(row["schedule"])
        if row["monitor_state"] == "monitoring":
            con.execute(
                "UPDATE jobs SET monitor_state='pausing',stop_reason='window',updated_at=? WHERE id=?",
                (now, job_id),
            )
            self._event(con, job_id, now, "window_closed", "监测窗口结束，等待当前回合结束")
            return
        start, end = next_window(schedule, now)
        if start > now:
            con.execute(
                """UPDATE jobs SET monitor_state='scheduled',next_start_at=?,window_end_at=NULL,queued_at=NULL,
                          updated_at=? WHERE id=?""",
                (start, now, job_id),
            )
            self._event(con, job_id, now, "window_missed", "上一个窗口已结束，等待下一次排期")
        elif end <= now:
            con.execute(
                """UPDATE jobs SET monitor_state='attention',next_start_at=NULL,window_end_at=NULL,
                          queued_at=NULL,updated_at=? WHERE id=?""",
                (now, job_id),
            )
            self._event(con, job_id, now, "window_missed", "预约窗口已结束，请重新安排或立即监测")
        else:
            con.execute(
                """UPDATE jobs SET monitor_state='queued',next_start_at=NULL,window_end_at=?,
                          queued_at=?,updated_at=? WHERE id=?""",
                (end, now, now, job_id),
            )
            self._event(con, job_id, now, "queued", "监测窗口已开放，任务进入队列")

    def claim(self, now):
        with self.connect(write=True) as con:
            if con.execute("SELECT 1 FROM jobs WHERE monitor_state IN ('monitoring','pausing') LIMIT 1").fetchone():
                return None
            row = con.execute(
                """SELECT id,config,(SELECT details FROM events WHERE job_id=jobs.id
                          AND kind='start' AND occurred_at=jobs.queued_at ORDER BY id DESC LIMIT 1) AS start_details
                      FROM jobs WHERE monitor_state='queued'
                      AND (window_end_at IS NULL OR window_end_at > ?)
                      AND NOT EXISTS (SELECT 1 FROM session_guards g WHERE g.thread_id=jobs.thread_id AND g.enabled=1)
                      AND NOT EXISTS (
                          SELECT 1 FROM plan_run_items i
                          JOIN plan_run_dependencies d ON d.run_id=i.run_id AND d.item_id=i.item_id
                          JOIN plan_run_items p ON p.job_id=d.prerequisite_job_id
                          WHERE i.job_id=jobs.id AND p.acceptance_result IS NOT 'passed'
                      ) ORDER BY queued_at,created_at,
                          COALESCE((SELECT ordinal FROM plan_run_items WHERE job_id=jobs.id),0),id LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE jobs SET monitor_state='monitoring',queued_at=NULL,updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            self._event(con, row["id"], now, "monitoring", "监测器已领取任务")
            config = json.loads(row["config"])
            retry = json.loads(row["start_details"] or "{}").get("retry_interrupted_turn")
            if retry:
                config["retry_interrupted_turn"] = retry
            return row["id"], config

    def should_stop(self, job_id, now):
        with self.connect() as con:
            row = self._job(con, job_id)
            deadline = row["window_end_at"]
            return row["monitor_state"] == "pausing" or (deadline is not None and deadline <= now)

    def progress(self, job_id, now, kind, message, details):
        codex = {
            "relay_started": "relay", "relay_finished": "quota",
            "running": "running", "approval": "approval", "waiting_for_quota": "quota",
            "verifying_quota": "quota", "completed": "completed", "reconnecting": "reconnecting",
            "manual_check": "attention", "resume_limit": "attention", "paused": "attention",
            "blocked": "attention", "budgetLimited": "attention",
        }.get(kind)
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            reset_count = max(row["reset_count"], details.get("reset_count", 0))
            next_check = details.get("next_check_at", row["next_check_at"] if kind in ("review", "reset") else None)
            con.execute(
                """UPDATE jobs SET codex_state=?,thread_id=?,resumes=?,reset_count=?,next_check_at=?,updated_at=?
                   WHERE id=?""",
                (codex or row["codex_state"], details.get("thread_id", row["thread_id"]),
                 details.get("resumes", row["resumes"]), reset_count, next_check, now, job_id),
            )
            if "quota" in details:
                con.execute(
                    "UPDATE quota SET data=?,fetched_at=?,error=NULL WHERE id=1",
                    (json_text(details["quota"]), now),
                )
            if kind not in ("quota_check", "synced"):
                self._event(con, job_id, now, kind, message, details)

    def finish(self, job_id, now, outcome, message, *, document_issues=None, verification=None):
        with self.connect(write=True) as con:
            row = self._job(con, job_id)
            status = outcome
            next_start = None
            codex = row["codex_state"]
            expired = row["window_end_at"] is not None and row["window_end_at"] <= now
            if outcome == "paused" and (row["stop_reason"] == "window" or expired):
                schedule = Schedule.model_validate_json(row["schedule"])
                if schedule.mode == "daily":
                    start, _ = next_window(schedule, now)
                    status, next_start = "scheduled", start
                    message = "监测窗口已关闭，已保留进度并等待下一窗口"
                else:
                    status = "attention"
                    message = "本次窗口已关闭，已保留进度"
            if outcome == "completed":
                codex = "completed"
            elif outcome in ("attention", "error") and codex not in ("attention", "unknown"):
                codex = "attention"
            con.execute(
                """UPDATE jobs SET monitor_state=?,codex_state=?,next_start_at=?,next_check_at=NULL,
                          window_end_at=NULL,stop_reason=NULL,updated_at=? WHERE id=?""",
                (status, codex, next_start, now, job_id),
            )
            if document_issues:
                con.execute("UPDATE plan_run_items SET document_issues=? WHERE job_id=?",
                            (json_text(document_issues), job_id))
                self._event(con, job_id, now, "document_changed", message, {"paths": document_issues})
            if verification:
                result, path, evidence = (verification[key] for key in ("result", "report_path", "evidence"))
                con.execute("INSERT INTO plan_verifications(job_id,result,report_path,evidence) VALUES(?,?,?,?)",
                            (job_id, result, path, evidence))
                if result in ("passed", "failed"):
                    con.execute("UPDATE plan_run_items SET acceptance_result=?,acceptance_evidence=? WHERE job_id=?",
                                (result, evidence, job_id))
                self._event(con, job_id, now, "verification", evidence, verification)
            self._event(con, job_id, now, "finished", message, {"state": status})

    def save_quota(self, now, data=None, error=None):
        with self.connect(write=True) as con:
            if data is None:
                con.execute("UPDATE quota SET error = ? WHERE id=1", (error,))
            else:
                con.execute(
                    "UPDATE quota SET data=?,fetched_at=?,error=NULL WHERE id=1",
                    (json_text(data), now),
                )

    def quota(self):
        with self.connect() as con:
            row = con.execute("SELECT data,fetched_at,error FROM quota WHERE id=1").fetchone()
            return {
                "data": json.loads(row["data"]) if row["data"] else None,
                "fetched_at": utc_iso(row["fetched_at"]), "error": row["error"],
            }
